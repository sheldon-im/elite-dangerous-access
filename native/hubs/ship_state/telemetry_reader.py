"""Core 1-hop Cobra ship-systems telemetry reader."""
from __future__ import annotations

import math
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.core.build_profiles import resolve_cargo_bay_offsets, resolve_cockpit_hud_offsets
from native.hubs.ship_state.bridges.collision import _is_orthonormal_basis
from native.core.memory import _is_plausible_user_ptr, _read_chunked
from native.collector.packet_session import PacketAnchorChanged
from native.core.status import LiveStatusSnapshot
from native.core.pools import CobraComponentPoolSpec
from .constants import (
    FSD_STATE_NAMES,
    _ALT_VALID_OFF,
    _ALT_VALUE_OFF,
    _ARCHETYPE_SHIP_ID_OFF,
    _ARCHETYPE_SHIP_TOKEN_OFF,
    _ARCHETYPE_SUBSPANS,
    _AUTOCRUISE_STATE_OFF,
    _CARGO_CAP_OFF,
    _CARGO_MASS_OFF,
    _CARGO_USED_OFF,
    _COCKPIT_HUD_VT_BY_BUILD,
    _COCKPIT_INFO_CTRL_VT_BY_BUILD,
    _COMP_ENTITY_OFFSET,
    _COMPONENT_SUBSPANS,
    _component_subspan_for_build,
    _DC_ACTIVE_ID_OFF,
    _DC_AUTO_DOCK_OFF,
    _DC_AUTO_LAUNCH_OFF,
    _DC_PHASE_OFF,
    _DEFENCE_ARCHETYPE_PTR_OFF,
    _DEFENCE_HULL_MAX_F32_OFF,
    _DEFENCE_HULL_RATIO_OFF,
    _DEFENCE_READ_SIZE,
    _DEFENCE_SHIELD_MAX_MJ_OFF,
    _DEFENCE_SHIELD_RATIO_OFF,
    _ENG_SPEED_MS_OFF,
    _ENG_SPEED_RATIO_OFF,
    _ENG_THROTTLE_RATIO_OFF,
    _FSD_CHARGE_DURATION_OFF,
    _FSD_CHARGE_ELAPSED_OFF,
    _FSD_COOLDOWN_DURATION_OFF,
    _FSD_COOLDOWN_ELAPSED_OFF,
    _FSD_STATE_OFF,
    _FUEL_BURN_F64_OFF,
    _FUEL_MAIN_CAP_OFF,
    _FUEL_MAIN_CUR_OFF,
    _FUEL_RES_CAP_OFF,
    _FUEL_RES_CUR_OFF,
    _FUEL_SUBSPANS,
    _HEAT_HUD_CAPACITY_SCALE,
    _HEAT_MGR_CUR_OFF,
    _HEAT_MGR_MAX_OFF,
    _HEAT_MGR_PTR_OFF,
    _HEAT_MGR_SUBSPANS,
    resolve_heat_mgr_vt,
    _HEAT_RATIO_OFF,
    _INFO_BRIDGE_PTR_OFF,
    _MAX_SLAB_SCAN_BYTES,
    _MIN_SLAB_SCAN_BYTES,
    _NIGHT_VISION_OFF,
    _PERSONALISATION_READ_SIZE,
    _PERSONALISATION_SHIP_IDENT_OFF,
    _PERSONALISATION_SHIP_NAME_OFF,
    _PHYS_BODY_ANG_OFF,
    _PHYS_BODY_MASS_OFF,
    _PHYS_BODY_MAT_OFF,
    _PHYS_BODY_PTR_OFF,
    _PHYS_BODY_SUBSPANS,
    _PHYS_BODY_VEL_OFF,
    _SCAN_LIST_HEAD_OFF,
    _SLAB_SIZE_HDR_OFFSET,
    _TARGET_ACTIVE_OFF,
    _TARGET_HAS_OFF,
    _TARGET_RESOLVED_OFF,
    _TARGET_SUB_PTR_OFF,
    _assemble_sparse_buffer,
    _axes_to_euler_deg,
    _clean_float,
    _decode_cobra_ref_string_raw,
    _prefetch_ship_components,
    _read_batch_chunked,
    _read_cobra_ref_string,
    _read_cobra_ref_strings_batch,
    _rethrow_if_packet_dead,
    _spec_map_for_build,
    decode_cobra_xor_float,
)
from .body_physics_reader import read_body_physics
from .mining_reader import read_ship_mining_view_in_packet
from .views import (
    ShipAssistView,
    ShipCargoView,
    ShipDefenceView,
    ShipEngineView,
    ShipFsdView,
    ShipFuelView,
    ShipHeatView,
    ShipIdentityView,
    ShipPhysicsView,
)


class ShipTelemetryReaderMixin:
    @staticmethod
    def _read_slab_size(session, mb: int, sp: CobraComponentPoolSpec, slab: int) -> int:
        try:
            hdr = session.read(slab, 0x50, mb + sp.pool_rva + sp.slab_offset, slab, 0x200)
            if len(hdr) >= 0x50:
                raw_sz = struct.unpack_from('<Q', hdr, _SLAB_SIZE_HDR_OFFSET)[0]
                if _MIN_SLAB_SCAN_BYTES <= raw_sz <= _MAX_SLAB_SCAN_BYTES:
                    return int(raw_sz)
        except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
            _rethrow_if_packet_dead(session, exc)
        return _MAX_SLAB_SCAN_BYTES

    @staticmethod
    def _parse_fuel_view(buf: bytes) -> ShipFuelView | None:
        main_cap = decode_cobra_xor_float(buf, _FUEL_MAIN_CAP_OFF)
        main_cur = decode_cobra_xor_float(buf, _FUEL_MAIN_CUR_OFF)
        res_cap = decode_cobra_xor_float(buf, _FUEL_RES_CAP_OFF)
        res_cur = decode_cobra_xor_float(buf, _FUEL_RES_CUR_OFF)
        burn_raw = struct.unpack_from('<d', buf, _FUEL_BURN_F64_OFF)[0]
        burn = _clean_float(burn_raw, min_v=0.0, max_v=10.0)
        if (
            main_cur is None
            or main_cap is None
            or res_cur is None
            or res_cap is None
            or not (0.0 <= main_cur <= 2000.0)
            or not (0.0 <= main_cap <= 2000.0)
            or not (0.0 <= res_cur <= 50.0)
            or not (0.0 <= res_cap <= 50.0)
        ):
            return None
        return ShipFuelView(
            main_current=main_cur,
            main_capacity=main_cap,
            reservoir_current=res_cur,
            reservoir_capacity=res_cap,
            burn_rate_t_per_s=burn,
        )

    def _resolve_player_fuel_and_entity(
        self,
        session,
        mb: int,
        sp: CobraComponentPoolSpec,
        slab: int,
        status_hint: LiveStatusSnapshot | None,
    ) -> tuple[int, ShipFuelView | None, bool]:
        """Locate the player ship's FuelManager slot & authoritative Cobra Entity across multi-ship slabs.

        Works in both Normal Space and Supercruise even when NPCs occupy slot 0 after
        a star-system jump: NPC ships have ``burn_rate == 0.0`` while the player ship has
        active fuel burn (and matches ``StatusManager.fuel_main``).
        Returns ``(entity_addr, fuel_view, ambiguous_multi_ship)``.
        """
        expected_vt_va = (mb + sp.vtable_rva) if sp.vtable_rva is not None else None
        fm_size = 0x280

        def _is_player_match(fv: ShipFuelView) -> bool:
            burn_ok = fv.burn_rate_t_per_s is not None and fv.burn_rate_t_per_s > 1e-7
            if status_hint is not None:
                main_match = abs(fv.main_current - status_hint.fuel_main) <= 0.05
                res_match = abs(fv.reservoir_current - status_hint.fuel_reservoir) <= 0.05
                if burn_ok and main_match:
                    return True
                return main_match and res_match
            return burn_ok

        # 1. Fast path: try cached slot (or slot 0) with zero slab scan
        cached = self._comp_slot_cache.get('FuelManager')
        fast_off = cached[1] if (cached is not None and cached[0] == slab) else sp.instance_offset
        use_batch = bool(getattr(session, 'supports_read_batch', False)) and callable(getattr(session, 'read_batch', None))
        try:
            if use_batch:
                owner_slot = mb + sp.pool_rva + sp.slab_offset
                span_lim = fast_off + fm_size + 0x200
                chunks = _read_batch_chunked(
                    session,
                    [(slab + fast_off + off, sz, owner_slot, slab, span_lim) for off, sz in _FUEL_SUBSPANS],
                )
                buf0 = _assemble_sparse_buffer(fm_size, _FUEL_SUBSPANS, chunks) or b''
            else:
                buf0 = session.read(slab + fast_off, fm_size, mb + sp.pool_rva + sp.slab_offset, slab, fast_off + fm_size + 0x200)
            if len(buf0) >= fm_size and (expected_vt_va is None or struct.unpack_from('<Q', buf0, 0)[0] == expected_vt_va):
                ent0 = struct.unpack_from('<Q', buf0, _COMP_ENTITY_OFFSET)[0]
                fv0 = self._parse_fuel_view(buf0)
                if _is_plausible_user_ptr(ent0) and fv0 is not None and _is_player_match(fv0):
                    if self._player_ship_entity and self._player_ship_entity != ent0:
                        self._comp_slot_cache.clear()
                    self._player_ship_entity = ent0
                    self._comp_slot_cache['FuelManager'] = (slab, fast_off)
                    return ent0, fv0, False
        except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
            _rethrow_if_packet_dead(session, exc)

        # 2. Multi-slot slab scan (<=64KB, chunked for older collector limits)
        slab_size = self._read_slab_size(session, mb, sp, slab)
        try:
            slab_buf = _read_chunked(session, slab, slab_size, mb + sp.pool_rva + sp.slab_offset, slab, slab_size + 0x200)
        except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
            _rethrow_if_packet_dead(session, exc)
            return self._player_ship_entity, None, False

        candidates: list[tuple[int, int, int, ShipFuelView]] = []
        limit = len(slab_buf) - fm_size
        for off in range(sp.instance_offset, max(sp.instance_offset, limit + 1), 8):
            if expected_vt_va is not None and struct.unpack_from('<Q', slab_buf, off)[0] != expected_vt_va:
                continue
            ent = struct.unpack_from('<Q', slab_buf, off + _COMP_ENTITY_OFFSET)[0]
            if not _is_plausible_user_ptr(ent):
                continue
            fv = self._parse_fuel_view(slab_buf[off:off + fm_size])
            if fv is None:
                continue
            score = 0
            if fv.burn_rate_t_per_s is not None and fv.burn_rate_t_per_s > 1e-7:
                score += 4
            if status_hint is not None:
                if abs(fv.main_current - status_hint.fuel_main) <= 0.05:
                    score += 4
                if abs(fv.reservoir_current - status_hint.fuel_reservoir) <= 0.05:
                    score += 2
            candidates.append((score, off, ent, fv))

        if not candidates:
            return self._player_ship_entity, None, False
        candidates.sort(key=lambda item: item[0], reverse=True)
        best_score, best_off, best_ent, best_fv = candidates[0]
        # Accept only a positively identified player slot or the sole slot in a single-ship slab.
        if best_score == 0 and len(candidates) > 1:
            return self._player_ship_entity, None, True
        if self._player_ship_entity and self._player_ship_entity != best_ent:
            self._comp_slot_cache.clear()
        self._player_ship_entity = best_ent
        self._comp_slot_cache['FuelManager'] = (slab, best_off)
        return best_ent, best_fv, False

    def read_telemetry_in_packet(
        self,
        session,
        game: dict[str, Any],
        *,
        include_components: bool = False,
        status_hint: LiveStatusSnapshot | None = None,
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        """Read all verified 1-hop ship components inside an ALREADY-OPEN fast packet."""
        ok, build_id, mb = self._ensure_identity(session, game)
        if not ok or build_id is None or mb is None:
            return {}
        specs = _spec_map_for_build(build_id)
        if not specs or not callable(getattr(session, 'module_batch', None)):
            return {}

        core_names = (
            'FuelManager',
            'VesselHeatComponent',
            'CargoBuckets',
            'DefenceSystem',
            'ShipPersonalisationComponent',
            'ShipPhysicsComponent',
            'EngineSystem',
            'ShipHyperdriveComponent',
            'DockingComputer',
            'AutoCruise',
            'ScanWarning',
            'TargettingSystem',
            'LocationTargetingSystem',
            'VesselAltitudeComponent',
            'ShipNightVision',
            'CockpitDataComponent',
            'CruiseModeComponent',
            'SpaceLocationComponent',
            'ShipMiningComponent',
            'DroneControlModuleComponent',
        )
        query_specs = [specs[nm] for nm in core_names if nm in specs]
        if not query_specs:
            return {}

        slab_blobs = session.module_batch([(sp.pool_rva + sp.slab_offset, 8) for sp in query_specs])
        resolved_slabs: dict[str, tuple[CobraComponentPoolSpec, int]] = {}
        null_slab_names: set[str] = set()
        for sp, raw in zip(query_specs, slab_blobs):
            if len(raw) < 8:
                continue
            slab = struct.unpack('<Q', raw[:8])[0]
            if slab == 0:
                null_slab_names.add(sp.name)
            elif _is_plausible_user_ptr(slab):
                resolved_slabs[sp.name] = (sp, slab)

        # 1. FuelManager establishes the authoritative Player Ship Entity across multi-ship slabs
        if status_hint is None and self._latest is not None:
            status_hint = self._latest.status
        ship_entity = self._player_ship_entity
        fuel_view: ShipFuelView | None = None
        ambiguous_multi_ship = False
        if 'FuelManager' in resolved_slabs:
            fm_sp, fm_slab = resolved_slabs['FuelManager']
            ship_entity, fuel_view, ambiguous_multi_ship = self._resolve_player_fuel_and_entity(
                session, mb, fm_sp, fm_slab, status_hint,
            )

        use_batch = (
            bool(getattr(session, 'supports_read_batch', False))
            and callable(getattr(session, 'read_batch', None))
        )
        prefetched: dict[str, tuple[int, bytes]] = (
            _prefetch_ship_components(
                session,
                build_id=str(build_id),
                mb=mb,
                resolved_slabs=resolved_slabs,
                comp_slot_cache=self._comp_slot_cache,
                ship_entity=ship_entity,
            )
            if use_batch and not (ambiguous_multi_ship and not ship_entity)
            else {}
        )

        def _read_verified(name: str, size: int) -> tuple[int, bytes] | None:
            if ambiguous_multi_ship and not ship_entity:
                return None
            pre = prefetched.get(name)
            if pre is not None:
                return pre
            entry = resolved_slabs.get(name)
            if entry is None:
                return None
            sp, slab = entry
            expected_vt_va = (mb + sp.vtable_rva) if sp.vtable_rva is not None else None

            # Fast path: cached slot (or slot 0) verified against vtable AND player ship_entity
            cached = self._comp_slot_cache.get(name)
            fast_off = cached[1] if (cached is not None and cached[0] == slab) else sp.instance_offset
            try:
                sub_entry = _component_subspan_for_build(name, str(build_id)) if use_batch else None
                if sub_entry is not None:
                    tot_sz, spans = sub_entry
                    owner_slot = mb + sp.pool_rva + sp.slab_offset
                    span_lim = fast_off + tot_sz + 0x200
                    chunks = _read_batch_chunked(
                        session,
                        [(slab + fast_off + off, sz, owner_slot, slab, span_lim) for off, sz in spans],
                    )
                    buf = _assemble_sparse_buffer(tot_sz, spans, chunks) or b''
                elif size <= 0x400:
                    buf = session.read(
                        slab + fast_off,
                        size,
                        mb + sp.pool_rva + sp.slab_offset,
                        slab,
                        fast_off + size + 0x200,
                    )
                else:
                    buf = _read_chunked(
                        session,
                        slab + fast_off,
                        size,
                        mb + sp.pool_rva + sp.slab_offset,
                        slab,
                        fast_off + size + 0x200,
                    )
                if (
                    len(buf) >= max(0x40, size)
                    and (expected_vt_va is None or struct.unpack_from('<Q', buf, 0)[0] == expected_vt_va)
                    and (not ship_entity or struct.unpack_from('<Q', buf, _COMP_ENTITY_OFFSET)[0] == ship_entity)
                ):
                    self._comp_slot_cache[name] = (slab, fast_off)
                    return slab + fast_off, buf
            except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                _rethrow_if_packet_dead(session, exc)

            # Multi-slot re-lock: scan the component's slab (<=64KB, chunked)
            # for the slot matching player ship_entity (happens only once per system jump).
            if not ship_entity:
                return None
            slab_size = self._read_slab_size(session, mb, sp, slab)
            try:
                slab_buf = _read_chunked(session, slab, slab_size, mb + sp.pool_rva + sp.slab_offset, slab, slab_size + 0x200)
            except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                _rethrow_if_packet_dead(session, exc)
                return None
            limit = len(slab_buf) - size
            for off in range(sp.instance_offset, max(sp.instance_offset, limit + 1), 8):
                if expected_vt_va is not None and struct.unpack_from('<Q', slab_buf, off)[0] != expected_vt_va:
                    continue
                if struct.unpack_from('<Q', slab_buf, off + _COMP_ENTITY_OFFSET)[0] == ship_entity:
                    self._comp_slot_cache[name] = (slab, off)
                    return slab + off, slab_buf[off:off + size]
            return None

        heat_view: ShipHeatView | None = None
        cargo_view: ShipCargoView | None = None
        physics_view: ShipPhysicsView | None = None
        engine_view: ShipEngineView | None = None
        fsd_view: ShipFsdView | None = None
        assist_kwargs: dict[str, Any] = {}

        def _entity_matches(buf: bytes) -> bool:
            if not ship_entity:
                return True
            ent = struct.unpack_from('<Q', buf, _COMP_ENTITY_OFFSET)[0]
            return ent == ship_entity

        # Resolve components & batch Wave 2 1-hop dependent pointers + Cobra strings
        vh = _read_verified('VesselHeatComponent', 0x1A0)
        cb_off = resolve_cargo_bay_offsets(str(build_id))
        cb = _read_verified('CargoBuckets', cb_off.read_size) if cb_off is not None else None
        sp_read = _read_verified('ShipPhysicsComponent', 0x480)
        ds = _read_verified('DefenceSystem', _DEFENCE_READ_SIZE)
        sp_comp = _read_verified('ShipPersonalisationComponent', _PERSONALISATION_READ_SIZE)

        hm_vt = resolve_heat_mgr_vt(str(build_id))
        hm_ptr = struct.unpack_from('<Q', vh[1], _HEAT_MGR_PTR_OFF)[0] if (vh is not None and _entity_matches(vh[1])) else 0
        body_ptr = struct.unpack_from('<Q', sp_read[1], _PHYS_BODY_PTR_OFF)[0] if (sp_read is not None and _entity_matches(sp_read[1])) else 0
        arch_ptr = struct.unpack_from('<Q', ds[1], _DEFENCE_ARCHETYPE_PTR_OFF)[0] if (ds is not None and _entity_matches(ds[1])) else 0
        nm_p = struct.unpack_from('<Q', sp_comp[1], _PERSONALISATION_SHIP_NAME_OFF)[0] if (sp_comp is not None and _entity_matches(sp_comp[1])) else 0
        id_p_pers = struct.unpack_from('<Q', sp_comp[1], _PERSONALISATION_SHIP_IDENT_OFF)[0] if (sp_comp is not None and _entity_matches(sp_comp[1])) else 0

        pre_hud = prefetched.get('CockpitHUD')
        pre_info = prefetched.get('CockpitInfoPanelController')
        hud_off = resolve_cockpit_hud_offsets(str(build_id)) if pre_hud is not None else None
        prefetched_dep: dict[str, Any] = {}
        if use_batch:
            w2_reqs: list[tuple[int, int, int, int, int]] = []
            w2_tags: list[tuple[str, int]] = []
            if vh is not None and _entity_matches(vh[1]) and hm_vt is not None and _is_plausible_user_ptr(hm_ptr):
                for off, sz in _HEAT_MGR_SUBSPANS:
                    w2_reqs.append((hm_ptr + off, sz, vh[0] + _HEAT_MGR_PTR_OFF, hm_ptr, 0x300))
                w2_tags.append(('hm', len(_HEAT_MGR_SUBSPANS)))
            if sp_read is not None and _entity_matches(sp_read[1]) and _is_plausible_user_ptr(body_ptr):
                for off, sz in _PHYS_BODY_SUBSPANS:
                    w2_reqs.append((body_ptr + off, sz, sp_read[0] + _PHYS_BODY_PTR_OFF, body_ptr, 0x300))
                w2_tags.append(('body', len(_PHYS_BODY_SUBSPANS)))
            if ds is not None and _entity_matches(ds[1]) and _is_plausible_user_ptr(arch_ptr):
                for off, sz in _ARCHETYPE_SUBSPANS:
                    w2_reqs.append((arch_ptr + off, sz, ds[0] + _DEFENCE_ARCHETYPE_PTR_OFF, arch_ptr, 0x100))
                w2_tags.append(('arch', len(_ARCHETYPE_SUBSPANS)))
            if sp_comp is not None and _entity_matches(sp_comp[1]):
                if _is_plausible_user_ptr(nm_p):
                    w2_reqs.append((nm_p, 0x14 + 80, sp_comp[0] + _PERSONALISATION_SHIP_NAME_OFF, nm_p, 0x40 + 80))
                    w2_tags.append(('ship_name', 1))
                if _is_plausible_user_ptr(id_p_pers):
                    w2_reqs.append((id_p_pers, 0x14 + 32, sp_comp[0] + _PERSONALISATION_SHIP_IDENT_OFF, id_p_pers, 0x40 + 32))
                    w2_tags.append(('ship_ident', 1))
            if pre_info is not None:
                info_va, info_buf = pre_info
                br_ptr = struct.unpack_from('<Q', info_buf, _INFO_BRIDGE_PTR_OFF)[0]
                if _is_plausible_user_ptr(br_ptr):
                    w2_reqs.append((br_ptr, 0x18, info_va + _INFO_BRIDGE_PTR_OFF, br_ptr, 0x40))
                    w2_tags.append(('bridge_raw', 1))
            if pre_hud is not None and hud_off is not None:
                hud_va, hud_buf = pre_hud
                for key_nm, off in (
                    ('hud_name', hud_off.target_name_off),
                    ('hud_sys', hud_off.target_system_off),
                    ('hud_dist', hud_off.target_dist_str_off),
                    ('hud_tok', hud_off.target_type_token_off),
                ):
                    s_ptr = struct.unpack_from('<Q', hud_buf, off)[0]
                    if _is_plausible_user_ptr(s_ptr):
                        w2_reqs.append((s_ptr, 0x14 + 108, hud_va + off, s_ptr, 0x40 + 108))
                        w2_tags.append((key_nm, 1))
            if w2_reqs:
                try:
                    w2_blobs = _read_batch_chunked(session, w2_reqs)
                    pos = 0
                    for tag, cnt in w2_tags:
                        prefetched_dep[tag] = w2_blobs[pos:pos + cnt]
                        pos += cnt
                except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                    _rethrow_if_packet_dead(session, exc)

        # 2. VesselHeatComponent + HeatManager
        if vh is not None and _entity_matches(vh[1]):
            vh_inst, buf = vh
            raw_ratio = _clean_float(struct.unpack_from('<f', buf, _HEAT_RATIO_OFF)[0], min_v=0.0, max_v=10.0)
            thermal_e: float | None = None
            thermal_c: float | None = None
            if hm_vt is not None and _is_plausible_user_ptr(hm_ptr):
                hm_buf: bytes | None = None
                if 'hm' in prefetched_dep:
                    hm_buf = _assemble_sparse_buffer(0x170, _HEAT_MGR_SUBSPANS, prefetched_dep['hm'])
                if hm_buf is None:
                    try:
                        hm_buf = session.read(hm_ptr, 0x170, vh_inst + _HEAT_MGR_PTR_OFF, hm_ptr, 0x300)
                    except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                        _rethrow_if_packet_dead(session, exc)
                if hm_buf is not None and len(hm_buf) >= 0x168 and struct.unpack_from('<Q', hm_buf, 0)[0] == mb + hm_vt:
                    ce = decode_cobra_xor_float(hm_buf, _HEAT_MGR_CUR_OFF)
                    mc = decode_cobra_xor_float(hm_buf, _HEAT_MGR_MAX_OFF)
                    if ce is not None and mc is not None and 0.0 <= ce <= 10000.0 and 1.0 <= mc <= 10000.0:
                        thermal_e = ce
                        thermal_c = mc
                        if raw_ratio is None:
                            raw_ratio = ce / mc
            if raw_ratio is not None:
                heat_view = ShipHeatView(
                    heat_ratio=raw_ratio / _HEAT_HUD_CAPACITY_SCALE,
                    thermal_energy=thermal_e,
                    thermal_capacity=thermal_c,
                )

        # 3. CargoBuckets
        if cb is not None and cb_off is not None and _entity_matches(cb[1]):
            _, buf = cb
            if len(buf) >= max(cb_off.cap_off, cb_off.used_off, cb_off.mass_off) + 4:
                cap = struct.unpack_from('<i', buf, cb_off.cap_off)[0]
                used = struct.unpack_from('<i', buf, cb_off.used_off)[0]
                mass = _clean_float(struct.unpack_from('<f', buf, cb_off.mass_off)[0], min_v=0.0, max_v=5000.0)
                if 0 <= cap <= 2000 and 0 <= used <= 2000:
                    cargo_view = ShipCargoView(used=int(used), capacity=int(cap), mass_tonnes=mass or 0.0)

        # 4. ShipPhysicsComponent -> physics_body (4x4 matrix, linear/angular velocity, mass)
        if sp_read is not None and _entity_matches(sp_read[1]):
            sp_inst, buf = sp_read
            if _is_plausible_user_ptr(body_ptr):
                braw = (
                    _assemble_sparse_buffer(0x200, _PHYS_BODY_SUBSPANS, prefetched_dep['body']) or b''
                    if 'body' in prefetched_dep
                    else b''
                )
                if len(braw) < 0x200:
                    try:
                        braw = session.read(body_ptr, 0x200, sp_inst + _PHYS_BODY_PTR_OFF, body_ptr, 0x300)
                    except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                        _rethrow_if_packet_dead(session, exc)
                        braw = b''
                if len(braw) >= 0x200:
                    mat = struct.unpack_from('<16f', braw, _PHYS_BODY_MAT_OFF)
                    right = (mat[0], mat[1], mat[2])
                    up = (mat[4], mat[5], mat[6])
                    fwd = (mat[8], mat[9], mat[10])
                    pos = (mat[12], mat[13], mat[14])
                    if all(math.isfinite(x) for x in pos) and _is_orthonormal_basis(right, up, fwd):
                        vel = struct.unpack_from('<3f', braw, _PHYS_BODY_VEL_OFF)
                        ang = struct.unpack_from('<3f', braw, _PHYS_BODY_ANG_OFF)
                        if not all(math.isfinite(x) for x in vel):
                            vel = (0.0, 0.0, 0.0)
                        if not all(math.isfinite(x) for x in ang):
                            ang = (0.0, 0.0, 0.0)
                        elif math.sqrt(ang[0] ** 2 + ang[1] ** 2 + ang[2] ** 2) > 10.0:
                            # Guard against hyperspace/FSD transition physics spikes (>~573 deg/s)
                            ang = (0.0, 0.0, 0.0)
                        speed = math.sqrt(vel[0] ** 2 + vel[1] ** 2 + vel[2] ** 2)
                        mass_t = _clean_float(
                            struct.unpack_from('<f', braw, _PHYS_BODY_MASS_OFF)[0],
                            min_v=1.0,
                            max_v=50000.0,
                        )
                        pitch_d, roll_d, yaw_d = _axes_to_euler_deg(right, up, fwd)
                        physics_view = ShipPhysicsView(
                            ship_pos=pos,
                            ship_right=right,
                            ship_up=up,
                            ship_forward=fwd,
                            linear_velocity=vel,
                            angular_velocity=ang,
                            speed_m_s=speed,
                            total_mass_t=mass_t,
                            pitch_deg=pitch_d,
                            roll_deg=roll_d,
                            yaw_deg=yaw_d,
                            physics_body_addr=body_ptr,
                        )

        # 4b. EngineSystem (real-time speed including Supercruise m/s -> c, plus throttle/speed ratio)
        eng_read = _read_verified('EngineSystem', 0x6C0)
        if eng_read is not None and _entity_matches(eng_read[1]):
            _, buf = eng_read
            spd_ms = _clean_float(struct.unpack_from('<f', buf, _ENG_SPEED_MS_OFF)[0], min_v=0.0, max_v=1e14)
            thr_r = _clean_float(struct.unpack_from('<f', buf, _ENG_THROTTLE_RATIO_OFF)[0], min_v=0.0, max_v=2.0)
            spd_r = _clean_float(struct.unpack_from('<f', buf, _ENG_SPEED_RATIO_OFF)[0], min_v=0.0, max_v=2.0)
            if spd_ms is not None:
                engine_view = ShipEngineView(
                    speed_m_s=spd_ms,
                    throttle_ratio=thr_r,
                    speed_ratio=spd_r,
                )

        # 5. ShipHyperdriveComponent
        fsd_read = _read_verified('ShipHyperdriveComponent', 0x7D0)
        if fsd_read is not None and _entity_matches(fsd_read[1]):
            _, buf = fsd_read
            st_code = int(buf[_FSD_STATE_OFF])
            c_el = _clean_float(struct.unpack_from('<f', buf, _FSD_CHARGE_ELAPSED_OFF)[0], min_v=0.0, max_v=300.0) or 0.0
            c_du = _clean_float(struct.unpack_from('<f', buf, _FSD_CHARGE_DURATION_OFF)[0], min_v=0.0, max_v=300.0) or 0.0
            cd_el = _clean_float(struct.unpack_from('<f', buf, _FSD_COOLDOWN_ELAPSED_OFF)[0], min_v=0.0, max_v=300.0) or 0.0
            cd_du = _clean_float(struct.unpack_from('<f', buf, _FSD_COOLDOWN_DURATION_OFF)[0], min_v=0.0, max_v=300.0) or 0.0
            fsd_view = ShipFsdView(
                state_code=st_code,
                state_name=FSD_STATE_NAMES.get(st_code, f'state_{st_code}'),
                charge_elapsed_s=c_el,
                charge_duration_s=c_du,
                cooldown_elapsed_s=cd_el,
                cooldown_duration_s=cd_du,
            )

        # 6. Assists, ScanWarning, TargettingSystem, VesselAltitudeComponent, ShipNightVision
        dc = _read_verified('DockingComputer', 0x3E0)
        if dc is not None and _entity_matches(dc[1]):
            _, buf = dc
            active_id = struct.unpack_from('<i', buf, _DC_ACTIVE_ID_OFF)[0]
            assist_kwargs['docking_computer_installed'] = active_id != -1
            assist_kwargs['docking_computer_phase'] = int(struct.unpack_from('<i', buf, _DC_PHASE_OFF)[0])
            assist_kwargs['auto_dock_enabled'] = bool(buf[_DC_AUTO_DOCK_OFF])
            assist_kwargs['auto_launch_enabled'] = bool(buf[_DC_AUTO_LAUNCH_OFF])

        ac = _read_verified('AutoCruise', 0x260)
        if ac is not None and _entity_matches(ac[1]):
            _, buf = ac
            assist_kwargs['supercruise_assist_active'] = struct.unpack_from('<i', buf, _AUTOCRUISE_STATE_OFF)[0] != -1

        sw = _read_verified('ScanWarning', 0x360)
        if sw is not None and _entity_matches(sw[1]):
            sw_inst, buf = sw
            list_head = sw_inst + _SCAN_LIST_HEAD_OFF
            first_node = struct.unpack_from('<Q', buf, _SCAN_LIST_HEAD_OFF)[0]
            if _is_plausible_user_ptr(first_node):
                assist_kwargs['is_being_scanned'] = first_node != list_head

        ts = _read_verified('TargettingSystem', 0x440)
        if ts is not None and _entity_matches(ts[1]):
            _, buf = ts
            has_tgt = bool(buf[_TARGET_HAS_OFF]) and bool(buf[_TARGET_ACTIVE_OFF])
            assist_kwargs['has_target'] = has_tgt
            assist_kwargs['target_resolved'] = has_tgt and bool(buf[_TARGET_RESOLVED_OFF])
            assist_kwargs['has_subtarget'] = _is_plausible_user_ptr(struct.unpack_from('<Q', buf, _TARGET_SUB_PTR_OFF)[0])

        va = _read_verified('VesselAltitudeComponent', 0x440)
        if va is not None and _entity_matches(va[1]):
            _, buf = va
            has_alt = bool(buf[_ALT_VALID_OFF])
            assist_kwargs['has_native_altitude'] = has_alt
            if has_alt:
                assist_kwargs['native_altitude_m'] = _clean_float(
                    struct.unpack_from('<f', buf, _ALT_VALUE_OFF)[0],
                    min_v=-1000.0,
                    max_v=1e9,
                )

        nv = _read_verified('ShipNightVision', 0x1C0)
        if nv is not None and _entity_matches(nv[1]):
            _, buf = nv
            assist_kwargs['night_vision_enabled'] = bool(buf[_NIGHT_VISION_OFF])

        assist_view = ShipAssistView(**assist_kwargs) if assist_kwargs else None

        # 6b. DefenceSystem (hull/shield integrity + ship archetype) & ShipPersonalisationComponent
        defence_view: ShipDefenceView | None = None
        ship_type_id = ''
        ship_type_token = ''
        ship_name = ''
        ship_ident = ''
        if ds is not None and _entity_matches(ds[1]):
            ds_inst, ds_buf = ds
            sh_r = decode_cobra_xor_float(ds_buf, _DEFENCE_SHIELD_RATIO_OFF)
            sh_mj = decode_cobra_xor_float(ds_buf, _DEFENCE_SHIELD_MAX_MJ_OFF)
            hu_r = decode_cobra_xor_float(ds_buf, _DEFENCE_HULL_RATIO_OFF)
            hu_max = _clean_float(struct.unpack_from('<f', ds_buf, _DEFENCE_HULL_MAX_F32_OFF)[0], min_v=1.0, max_v=1e6)
            sh_r = _clean_float(sh_r, min_v=0.0, max_v=1.0) if sh_r is not None else None
            sh_mj = _clean_float(sh_mj, min_v=0.0, max_v=1e6) if sh_mj is not None else None
            hu_r = _clean_float(hu_r, min_v=0.0, max_v=1.0) if hu_r is not None else None
            sh_up = bool(status_hint.flags & (1 << 3)) if status_hint is not None else None
            if hu_r is not None or sh_r is not None or hu_max is not None:
                defence_view = ShipDefenceView(
                    hull_ratio=hu_r, hull_max=hu_max, shield_ratio=sh_r, shield_max_mj=sh_mj, shields_up=sh_up,
                )
            if _is_plausible_user_ptr(arch_ptr):
                arch_buf = (
                    _assemble_sparse_buffer(0xA8, _ARCHETYPE_SUBSPANS, prefetched_dep['arch']) or b''
                    if 'arch' in prefetched_dep
                    else b''
                )
                if len(arch_buf) < 0xA0:
                    try:
                        arch_buf = session.read(arch_ptr, 0xA8, ds_inst + _DEFENCE_ARCHETYPE_PTR_OFF, arch_ptr, 0x100)
                    except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                        _rethrow_if_packet_dead(session, exc)
                        arch_buf = b''
                if len(arch_buf) >= 0xA0:
                    id_p = struct.unpack_from('<Q', arch_buf, _ARCHETYPE_SHIP_ID_OFF)[0]
                    tok_p = struct.unpack_from('<Q', arch_buf, _ARCHETYPE_SHIP_TOKEN_OFF)[0]
                    ship_type_id, ship_type_token = _read_cobra_ref_strings_batch(
                        session,
                        [(arch_ptr + _ARCHETYPE_SHIP_ID_OFF, id_p, 64), (arch_ptr + _ARCHETYPE_SHIP_TOKEN_OFF, tok_p, 80)],
                    )

        if sp_comp is not None and _entity_matches(sp_comp[1]):
            sp_inst, _sp_buf = sp_comp
            if 'ship_name' in prefetched_dep:
                ship_name = _decode_cobra_ref_string_raw(prefetched_dep['ship_name'][0], 80)
            elif _is_plausible_user_ptr(nm_p):
                ship_name = _read_cobra_ref_string(session, sp_inst + _PERSONALISATION_SHIP_NAME_OFF, nm_p, max_len=80)
            if 'ship_ident' in prefetched_dep:
                ship_ident = _decode_cobra_ref_string_raw(prefetched_dep['ship_ident'][0], 32)
            elif _is_plausible_user_ptr(id_p_pers):
                ship_ident = _read_cobra_ref_string(session, sp_inst + _PERSONALISATION_SHIP_IDENT_OFF, id_p_pers, max_len=32)

        identity_view = (
            ShipIdentityView(
                ship_type=ship_type_id,
                ship_type_token=ship_type_token,
                ship_name=ship_name,
                ship_ident=ship_ident,
            )
            if (ship_type_id or ship_name or ship_ident)
            else None
        )

        nav_target_view, ship_computer_view = self._read_nav_and_cockpit_views(
            session,
            build_id=build_id,
            mb=mb,
            resolved_slabs=resolved_slabs,
            _read_verified=_read_verified,
            _entity_matches=_entity_matches,
            ship_entity=ship_entity,
            status_hint=status_hint,
            now_mono=now_mono,
            prefetched=prefetched,
            prefetched_dep=prefetched_dep,
        )

        mining_view = read_ship_mining_view_in_packet(
            session,
            build_id=build_id,
            mb=mb,
            resolved_slabs=resolved_slabs,
            null_slab_names=null_slab_names,
            _read_verified=_read_verified,
            _entity_matches=_entity_matches,
            read_slab_size=self._read_slab_size,
            comp_slot_cache=self._comp_slot_cache,
            specs=specs,
        )

        body_physics_view = read_body_physics(
            session,
            build_id=str(build_id),
            mb=mb,
            read_verified=_read_verified,
            now_mono=now_mono,
        )

        active_components: tuple[str, ...] = ()
        if include_components:
            comp_map = self.pool_registry.resolve_active_components(
                session,
                game,
                preferred_entity=(ship_entity or None),
            )
            active_components = tuple(sorted(comp_map.keys()))

        return {
            'ship_entity_addr': ship_entity,
            'physics': physics_view,
            'engine': engine_view,
            'fuel': fuel_view,
            'heat': heat_view,
            'cargo': cargo_view,
            'fsd': fsd_view,
            'assist': assist_view,
            'defence': defence_view,
            'identity': identity_view,
            'nav_target': nav_target_view,
            'ship_computer': ship_computer_view,
            'mining': mining_view,
            'body_physics': body_physics_view,
            'active_components': active_components,
        }
