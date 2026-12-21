"""Always-on 1-hop native readers for fitted ship modules and per-commodity cargo inventory.

Verified on ``EliteDangerous64.exe`` (build ``ed5a8f8c...``) directly from Frontier's own
``ModulesInfo.json`` and ``Cargo.json`` C++ serialization paths:
- Fitted modules: ``CockpitDataComponent`` (``0x5FA6E30``, ``vt=0x5336728``) ``+ 0xBE8`` ->
  ``ModuleManager`` interface (``vt=0x559CF58``):
  - ``+0x150`` -> slot definition table (``+0x08`` array ptr, ``+0x10`` count, stride ``0x70``,
    ``+0x00`` C-string slot name)
  - ``+0x1D0`` -> ``u32`` slot count, ``+0x1D8`` -> parallel array (stride ``0x30``,
    ``+0x10`` -> ``ModuleBase + 0x58`` interface; ``mod_base + 0x1C8`` -> item descriptor;
    ``item_desc + 0x80`` -> ``CobraRefString`` canonical module symbol)
- Per-commodity cargo: ``CargoBayComponent`` (``0x5FA49D0``, ``vt=0x530B728``) ``+ 0x3C8``
  (interface ``+0x58 + 0x370``):
  - ``+0x3D8`` -> ``u64`` canister count, ``+0x3E0`` -> contiguous array of ``0x60``-byte
    canister slots (``+0x18`` -> ``CobraRefString`` commodity name, ``+0x28`` -> ``i64``
    mission id, ``+0x38`` -> ``u8`` stolen flag).

Pure read-only ``ModuleWatchSession`` reads only; fail-closed on unknown builds or races.
"""
from __future__ import annotations

import logging
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.build_profiles import resolve_cargo_bay_offsets
from native.datastore_bridge import _is_plausible_user_ptr, _read_chunked
from native.menu_watch_probe import PacketAnchorChanged
from native.ship_state.constants import (
    _read_cobra_ref_string,
    _rethrow_if_packet_dead,
)
from native.ui_root import CobraComponentPoolSpec, CobraPoolRegistry

from .models import CargoItemView, ModuleItemView

KNOWN_LOADOUT_POOLS_BY_BUILD: dict[str, tuple[CobraComponentPoolSpec, ...]] = {
    'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63': (
        CobraComponentPoolSpec('CockpitDataComponent', 0x5FA6E30, vtable_rva=0x5336728),
        CobraComponentPoolSpec('CargoBayComponent', 0x5FA49D0, vtable_rva=0x530B728),
    ),
    'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd': (
        CobraComponentPoolSpec('CockpitDataComponent', 0x606D0C0, vtable_rva=0x53E9660),
        CobraComponentPoolSpec('CargoBayComponent', 0x606AC40, vtable_rva=0x53BDF30),
    ),
    'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e': (
        CobraComponentPoolSpec('CockpitDataComponent', 0x606D0C0, vtable_rva=0x53E98A8),
        CobraComponentPoolSpec('CargoBayComponent', 0x606AC40, vtable_rva=0x53BE0A0),
    ),
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': (
        CobraComponentPoolSpec('CockpitDataComponent', 0x606D0D0, vtable_rva=0x53E9958),
        CobraComponentPoolSpec('CargoBayComponent', 0x606AC50, vtable_rva=0x53BE150),
    ),
}

_MM_IF_VT_BY_BUILD: dict[str, int] = {
    'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63': 0x559CF58,
    'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd': 0x56554A8,
    'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e': 0x5655708,
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': 0x56557E8,
}

# Verified offsets on build ed5a8f8c...
_CDC_MODULE_MGR_OFF = 0xBE8
_MM_MOD_COUNT_OFF = 0x1D0
_MM_MOD_ARRAY_PTR_OFF = 0x1D8
_MOD_ENTRY_STRIDE = 0x30
_MOD_ENTRY_IF_OFF = 0x10
_MOD_BASE_SUB_OFF = 0x58
_MOD_SLOT_NAME_PTR_OFF = 0x1A8
_MOD_ITEM_DESC_PTR_OFF = 0x1C8
_MOD_IF_SLOT_TO_DESC_OFF = _MOD_SLOT_NAME_PTR_OFF - _MOD_BASE_SUB_OFF  # 0x150
_MOD_IF_DESC_REL_OFF = _MOD_ITEM_DESC_PTR_OFF - _MOD_SLOT_NAME_PTR_OFF  # 0x20
_ITEM_DESC_SYMBOL_OFF = 0x80
_MAX_MODULE_SLOTS = 128

# Legacy ed5a8f8c CargoBayComponent offsets (kept for compatibility; runtime uses BuildProfile resolver).
# Note: ``stolen`` flag (+0x38) remains pending live 4.5.0.2 gameplay confirmation.
_CARGO_VEC_COUNT_OFF = 0x3D8
_CARGO_VEC_DATA_OFF = 0x3E0
_CARGO_ITEM_STRIDE = 0x60
_CARGO_ITEM_NAME_OFF = 0x18
_CARGO_ITEM_STOLEN_OFF = 0x38
_MAX_CARGO_CANISTERS = 512
_LOGGER = logging.getLogger(__name__)

# Cosmetic / rig / external-FX slots excluded from player gameplay module list
_IGNORED_SLOT_SUBSTRINGS: tuple[str, ...] = (
    'TestLegs',
    'DriveUnit',
    'ThrusterUnit',
    'Decal',
    'PaintJob',
    'ShipKit',
    'Bobble',
    'NamePlate',
    'EngineColour',
    'WeaponColour',
    'VoicePack',
    'VesselVoice',
    'StringLights',
    'CockpitColour',
    'HeatRadiator',
    '_Shield',
    'Livery',
)


def is_gameplay_module_slot(slot_name: str) -> bool:
    """Return True when ``slot_name`` is a real ship equipment slot (not livery/rig FX)."""
    if not slot_name:
        return False
    return not any(tok in slot_name for tok in _IGNORED_SLOT_SUBSTRINGS)


def aggregate_cargo_canisters(
    entries: list[tuple[str, bool]],
) -> tuple[CargoItemView, ...]:
    """Aggregate raw ``(commodity_name, is_stolen)`` canister slots into CargoItemView entries."""
    counts: dict[str, list[int]] = {}
    for raw_name, is_stolen in entries:
        nm = (raw_name or '').strip()
        if not nm:
            continue
        bucket = counts.get(nm)
        if bucket is None:
            bucket = [0, 0]
            counts[nm] = bucket
        bucket[0] += 1
        if is_stolen:
            bucket[1] += 1
    out = [
        CargoItemView(name=nm, localised_name=nm, count=tot, stolen=st)
        for nm, (tot, st) in sorted(counts.items(), key=lambda kv: (-kv[1][0], kv[0]))
    ]
    return tuple(out)


class NativeLoadoutCargoReader:
    """Cached 1-hop reader for always-on fitted ship modules and per-commodity cargo items."""

    def __init__(
        self,
        pools_by_build: dict[str, tuple[CobraComponentPoolSpec, ...]] | None = None,
    ) -> None:
        self._pools_by_build = (
            pools_by_build if pools_by_build is not None else KNOWN_LOADOUT_POOLS_BY_BUILD
        )
        self.pool_registry = CobraPoolRegistry(self._pools_by_build)
        # Signature cache: (mm_if, mod_arr, tuple_of_non_zero_(idx, mod_if)) -> tuple[ModuleItemView, ...]
        self._module_sig: tuple[Any, ...] | None = None
        self._cached_modules: tuple[ModuleItemView, ...] = ()
        self._logged_cargo_reject_builds: set[str] = set()

    def invalidate(self) -> None:
        self.pool_registry.invalidate()
        self._module_sig = None
        self._cached_modules = ()

    def read_fitted_modules_in_packet(
        self,
        session,
        game: dict[str, Any],
        *,
        build_id: str,
    ) -> tuple[ModuleItemView, ...] | None:
        """Read all installed gameplay ship modules inside an ALREADY-OPEN watch packet."""
        specs = self._pools_by_build.get(build_id)
        expected_mm_vt = _MM_IF_VT_BY_BUILD.get(build_id)
        if not specs or expected_mm_vt is None:
            return None
        mb = getattr(session, 'module_base', None)
        if not isinstance(mb, int) or mb <= 0:
            return None
        active = self.pool_registry.resolve_active_components(
            session, game, names=('CockpitDataComponent',),
        )
        cdc_inst = active.get('CockpitDataComponent')
        if not cdc_inst:
            return None
        cdc_sp = next((sp for sp in specs if sp.name == 'CockpitDataComponent'), None)
        if cdc_sp is None:
            return None
        cached_cdc = self.pool_registry._slot_cache.get('CockpitDataComponent')
        cdc_slab = cached_cdc[0] if cached_cdc is not None else (cdc_inst - cdc_sp.instance_offset)
        cdc_slot = mb + cdc_sp.pool_rva + cdc_sp.slab_offset

        try:
            mm_ptr_raw = session.read(
                cdc_inst + _CDC_MODULE_MGR_OFF,
                8,
                cdc_slot,
                cdc_slab,
                (cdc_inst - cdc_slab) + _CDC_MODULE_MGR_OFF + 0x40,
            )
            if len(mm_ptr_raw) < 8:
                return None
            mm_if = struct.unpack('<Q', mm_ptr_raw)[0]
            if not _is_plausible_user_ptr(mm_if):
                return None
            mm_buf = session.read(mm_if, 0x1F0, cdc_inst + _CDC_MODULE_MGR_OFF, mm_if, 0x240)
            if len(mm_buf) < 0x1E0:
                return None
            if struct.unpack_from('<Q', mm_buf, 0)[0] != (mb + expected_mm_vt):
                return None
            mod_cnt = struct.unpack_from('<I', mm_buf, _MM_MOD_COUNT_OFF)[0]
            mod_arr_ptr = struct.unpack_from('<Q', mm_buf, _MM_MOD_ARRAY_PTR_OFF)[0]
            if not (1 <= mod_cnt <= _MAX_MODULE_SLOTS) or not _is_plausible_user_ptr(mod_arr_ptr):
                return None

            mod_arr_bytes = _read_chunked(
                session,
                mod_arr_ptr,
                mod_cnt * _MOD_ENTRY_STRIDE,
                mm_if + _MM_MOD_ARRAY_PTR_OFF,
                mod_arr_ptr,
                mod_cnt * _MOD_ENTRY_STRIDE + 0x100,
            )
            if len(mod_arr_bytes) < mod_cnt * _MOD_ENTRY_STRIDE:
                return None
        except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
            _rethrow_if_packet_dead(session, exc)
            return None

        # Fast-path cache check: if the exact (slot_idx, mod_if) pointer table is unchanged,
        # skip all descriptor/string reads (costs only ~5 reads total!).
        present_pairs: list[tuple[int, int]] = []
        for idx in range(mod_cnt):
            mod_if = struct.unpack_from('<Q', mod_arr_bytes, idx * _MOD_ENTRY_STRIDE + _MOD_ENTRY_IF_OFF)[0]
            if _is_plausible_user_ptr(mod_if):
                present_pairs.append((idx, mod_if))
        sig = (mm_if, mod_arr_ptr, mod_cnt, tuple(present_pairs))
        if sig == self._module_sig and self._cached_modules:
            return self._cached_modules

        sym_cache: dict[int, str] = {}
        modules: list[ModuleItemView] = []
        had_slot_error = False
        for idx, mod_if in present_pairs:
            try:
                # Single 0x28-byte read on mod_if + 0x150 gets BOTH slot_name_ptr (+0x00)
                # and item_desc_ptr (+0x20), anchored cleanly to mod_arr_ptr + idx*0x30 + 0x10!
                mod_hdr = session.read(
                    mod_if + _MOD_IF_SLOT_TO_DESC_OFF,
                    0x28,
                    mod_arr_ptr + idx * _MOD_ENTRY_STRIDE + _MOD_ENTRY_IF_OFF,
                    mod_if,
                    0x200,
                )
                if len(mod_hdr) < 0x28:
                    had_slot_error = True
                    continue
                slot_ptr = struct.unpack_from('<Q', mod_hdr, 0)[0]
                desc_ptr = struct.unpack_from('<Q', mod_hdr, _MOD_IF_DESC_REL_OFF)[0]
                if not _is_plausible_user_ptr(slot_ptr):
                    continue
                slot_name = _read_cobra_ref_string(
                    session,
                    mod_if + _MOD_IF_SLOT_TO_DESC_OFF,
                    slot_ptr,
                    max_len=64,
                )
                if not slot_name:
                    had_slot_error = True
                    continue
                if not is_gameplay_module_slot(slot_name):
                    continue
                if not _is_plausible_user_ptr(desc_ptr):
                    continue
                item_sym = sym_cache.get(desc_ptr)
                if item_sym is None:
                    sym_ptr_raw = session.read(
                        desc_ptr + _ITEM_DESC_SYMBOL_OFF,
                        8,
                        mod_if + _MOD_IF_SLOT_TO_DESC_OFF + _MOD_IF_DESC_REL_OFF,
                        desc_ptr,
                        0x100,
                    )
                    if len(sym_ptr_raw) < 8:
                        had_slot_error = True
                        continue
                    sym_ptr = struct.unpack('<Q', sym_ptr_raw)[0]
                    if not _is_plausible_user_ptr(sym_ptr):
                        continue
                    item_sym = _read_cobra_ref_string(
                        session,
                        desc_ptr + _ITEM_DESC_SYMBOL_OFF,
                        sym_ptr,
                        max_len=96,
                    )
                    if not item_sym:
                        had_slot_error = True
                        continue
                    sym_cache[desc_ptr] = item_sym
            except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
                _rethrow_if_packet_dead(session, exc)
                had_slot_error = True
                continue
            if not item_sym:
                continue
            modules.append(ModuleItemView(
                slot=slot_name,
                item=item_sym,
                localised_name=item_sym,
                on=True,
            ))

        result = tuple(modules)
        if not had_slot_error:
            self._module_sig = sig
            self._cached_modules = result
        return result

    def read_cargo_items_in_packet(
        self,
        session,
        game: dict[str, Any],
        *,
        build_id: str,
        player_ship_entity: int | None = None,
    ) -> tuple[CargoItemView, ...] | None:
        """Read per-commodity cargo canister items from CargoBayComponent inside an open packet."""
        specs = self._pools_by_build.get(build_id)
        if not specs:
            return None
        cb_off = resolve_cargo_bay_offsets(build_id)
        if cb_off is None:
            if build_id not in self._logged_cargo_reject_builds:
                self._logged_cargo_reject_builds.add(build_id)
                _LOGGER.warning(
                    'NativeLoadoutCargoReader rejected cargo read (build=%s reason=unsupported_cargo_build)',
                    str(build_id)[:12],
                )
            return None
        mb = getattr(session, 'module_base', None)
        if not isinstance(mb, int) or mb <= 0:
            return None
        active = self.pool_registry.resolve_active_components(
            session,
            game,
            names=('CargoBayComponent',),
            preferred_entity=(player_ship_entity or None),
        )
        cb_inst = active.get('CargoBayComponent')
        if not cb_inst:
            return None
        cb_sp = next((sp for sp in specs if sp.name == 'CargoBayComponent'), None)
        if cb_sp is None:
            return None
        cached_cb = self.pool_registry._slot_cache.get('CargoBayComponent')
        cb_slab = cached_cb[0] if cached_cb is not None else (cb_inst - cb_sp.instance_offset)
        cb_slot = mb + cb_sp.pool_rva + cb_sp.slab_offset

        try:
            vec_raw = session.read(
                cb_inst + cb_off.vec_count_off,
                16,
                cb_slot,
                cb_slab,
                (cb_inst - cb_slab) + cb_off.vec_data_off + 0x40,
            )
            if len(vec_raw) < 16:
                return None
            count, data_ptr = struct.unpack('<QQ', vec_raw)
            if count == 0:
                return ()
            if count > _MAX_CARGO_CANISTERS or not _is_plausible_user_ptr(data_ptr):
                return None
            total_bytes = count * cb_off.entry_stride
            items_raw = _read_chunked(
                session,
                data_ptr,
                total_bytes,
                cb_inst + cb_off.vec_data_off,
                data_ptr,
                total_bytes + 0x100,
            )
            if len(items_raw) < total_bytes:
                return None
        except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
            _rethrow_if_packet_dead(session, exc)
            return None

        # Deduplicate CobraRefString reads by pointer (100t of one commodity = 1 RPM read!)
        str_cache: dict[int, str] = {}
        entries: list[tuple[str, bool]] = []
        for idx in range(count):
            base = idx * cb_off.entry_stride
            name_ptr = struct.unpack_from('<Q', items_raw, base + cb_off.name_ptr_off)[0]
            stolen_flag = bool(items_raw[base + cb_off.stolen_off])
            if not _is_plausible_user_ptr(name_ptr):
                continue
            nm = str_cache.get(name_ptr)
            if nm is None:
                nm = _read_cobra_ref_string(
                    session,
                    data_ptr + base + cb_off.name_ptr_off,
                    name_ptr,
                    max_len=96,
                )
                str_cache[name_ptr] = nm
            if nm:
                entries.append((nm, stolen_flag))
        return aggregate_cargo_canisters(entries)
