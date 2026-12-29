"""NavTarget, CockpitHUD, and CockpitInfoPanelController 1-hop telemetry reader."""
from __future__ import annotations

import struct
import time

from elite_access.native_client import NativeReadError
from native.core.build_profiles import resolve_cockpit_hud_offsets, resolve_location_targeting_offsets
from native.core.memory import _is_plausible_user_ptr, _read_chunked
from native.collector.packet_session import PacketAnchorChanged
from .constants import (
    COMPASS_MODE_NAMES,
    LOCATION_TARGET_TYPE_NAMES,
    resolve_cockpit_hud_vt,
    resolve_cockpit_info_ctrl_vt,
    resolve_info_bridge_vt,
    _INFO_BRIDGE_PTR_OFF,
    _INFO_BRIDGE_RES_PTR_OFF,
    _INFO_CTRL_READ_SIZE,
    _INFO_CTRL_SUBSPANS,
    _INFO_DANGER_VISIBLE_OFF,
    _INFO_FLIGHT_ALERT_OFF,
    _INFO_HEAT_ALERT_OFF,
    _INFO_LEAVING_SCENARIO_OFF,
    _INFO_LIFE_SUPPORT_ALARM_OFF,
    _INFO_LIFE_SUPPORT_FAILURE_S_OFF,
    _INFO_LIMPET_ALERT_OFF,
    _INFO_MISSILE_ALERT_OFF,
    _INFO_MSG_LIST_HEAD_OFF,
    _INFO_MSG_MAX_PENDING,
    _INFO_NAV_ALERT_OFF,
    _INFO_NEAR_HUD_BY_BUILD,
    _INFO_PROX_ALERT_OFF,
    _INFO_TORPEDO_ALERT_OFF,
    _LT_BODY_ADDR_OFF,
    _LT_ID_OFF,
    _LT_RADIUS_F64_OFF,
    _MAX_SLAB_SCAN_BYTES,
    _SUB_OFF,
    _assemble_sparse_buffer,
    _clean_float,
    _clean_opt_float,
    _decode_cobra_ref_string_raw,
    _parse_distance_token_m,
    _parse_system_name_token,
    _read_batch_chunked,
    _read_cobra_ref_strings_batch,
    _rethrow_if_packet_dead,
    decode_cobra_xor_bool,
    decode_cobra_xor_float,
)
from .views import (
    ShipComputerView,
    ShipNavTargetView,
    _clean_ship_computer_msg,
    _format_life_support_mmss,
)


class CockpitTelemetryMixin:
    def _read_nav_and_cockpit_views(
        self,
        session,
        *,
        build_id: str,
        mb: int,
        resolved_slabs: dict,
        _read_verified,
        _entity_matches,
        ship_entity: int,
        status_hint,
        now_mono: float | None = None,
        prefetched: dict[str, tuple[int, bytes]] | None = None,
        prefetched_dep: dict[str, list[bytes]] | None = None,
    ) -> tuple[ShipNavTargetView | None, ShipComputerView | None]:
        ship_computer_view: ShipComputerView | None = None
        # 7. LocationTargetingSystem + CockpitHUD (CockpitDataComponent) -> ShipNavTargetView
        nav_target_view: ShipNavTargetView | None = None
        lts_sub_va = 0
        locked_id = -1
        sys_target_count = 0
        lt_type_code: int | None = None
        lt_body_addr = 0
        lt_radius_m: float | None = None

        lts_off = resolve_location_targeting_offsets(str(build_id))
        lts = _read_verified('LocationTargetingSystem', lts_off.read_size) if lts_off is not None else None
        if (
            lts is not None
            and lts_off is not None
            and _entity_matches(lts[1])
            and len(lts[1]) >= max(lts_off.map_buf_off + 8, lts_off.locked_id_off + 4)
        ):
            lts_inst, lts_buf = lts
            lts_sub_va = lts_inst + _SUB_OFF
            locked_id = int(struct.unpack_from('<i', lts_buf, lts_off.locked_id_off)[0])
            raw_cnt = struct.unpack_from('<Q', lts_buf, lts_off.map_count_off)[0]
            sys_target_count = int(raw_cnt) if raw_cnt <= 4096 else 0
            map_cap = struct.unpack_from('<Q', lts_buf, lts_off.map_cap_off)[0]
            map_buf_ptr = struct.unpack_from('<Q', lts_buf, lts_off.map_buf_off)[0]
            if locked_id >= 0:
                cached_meta = self._nav_target_meta_cache
                if cached_meta is not None and cached_meta[0] == locked_id and cached_meta[1] == map_buf_ptr:
                    lt_type_code, lt_body_addr, lt_radius_m = cached_meta[2], cached_meta[3], cached_meta[4]
                elif 0 < map_cap <= 4096 and (map_cap & (map_cap - 1)) == 0 and _is_plausible_user_ptr(map_buf_ptr):
                    bitset_bytes = ((map_cap + 63) // 64) * 8
                    total_map_bytes = bitset_bytes + map_cap * 16
                    if total_map_bytes <= _MAX_SLAB_SCAN_BYTES:
                        try:
                            mbuf = _read_chunked(
                                session,
                                map_buf_ptr,
                                total_map_bytes,
                                lts_inst + lts_off.map_buf_off,
                                map_buf_ptr,
                                total_map_bytes + 0x200,
                            )
                            if len(mbuf) >= total_map_bytes:
                                want_u32 = locked_id & 0xFFFFFFFF
                                for bidx in range(map_cap):
                                    word = struct.unpack_from('<Q', mbuf, (bidx >> 6) * 8)[0]
                                    if not ((word >> (bidx & 63)) & 1):
                                        continue
                                    eo = bitset_bytes + bidx * 16
                                    key_u64, lt_ptr = struct.unpack_from('<QQ', mbuf, eo)
                                    if (key_u64 & 0xFFFFFFFF) == want_u32 and _is_plausible_user_ptr(lt_ptr):
                                        lt_type_off = lts_off.lt_type_off
                                        lt_read_size = max(0x190, lt_type_off + 4)
                                        lt_raw = session.read(lt_ptr, lt_read_size, map_buf_ptr + eo + 8, lt_ptr, 0x240)
                                        if len(lt_raw) >= lt_type_off + 4:
                                            lt_id_check = struct.unpack_from('<i', lt_raw, _LT_ID_OFF)[0]
                                            if lt_id_check == locked_id:
                                                lt_type_code = int(struct.unpack_from('<I', lt_raw, lt_type_off)[0])
                                                lt_body_addr = int(struct.unpack_from('<Q', lt_raw, _LT_BODY_ADDR_OFF)[0])
                                                lt_radius_m = _clean_float(
                                                    struct.unpack_from('<d', lt_raw, _LT_RADIUS_F64_OFF)[0],
                                                    min_v=0.0,
                                                    max_v=1e15,
                                                )
                                                self._nav_target_meta_cache = (
                                                    locked_id,
                                                    map_buf_ptr,
                                                    lt_type_code,
                                                    lt_body_addr,
                                                    lt_radius_m,
                                                )
                                        break
                        except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                            _rethrow_if_packet_dead(session, exc)
            else:
                self._nav_target_meta_cache = None

        # Read CockpitHUD sub-object (vt=0x531fe28) & CockpitInfoPanelController (vt=0x5320db0)
        # inside CockpitDataComponent slab
        use_batch = (
            bool(getattr(session, 'supports_read_batch', False))
            and callable(getattr(session, 'read_batch', None))
        )
        hud_vt_rva = resolve_cockpit_hud_vt(str(build_id))
        hud_off = resolve_cockpit_hud_offsets(str(build_id))
        info_vt_rva = resolve_cockpit_info_ctrl_vt(str(build_id))
        info_bridge_vt_rva = resolve_info_bridge_vt(str(build_id))
        hud_va = 0
        hud_buf: bytes | None = None
        cd_buf_shared: bytes | None = None
        pre_hud_va = 0
        if hud_vt_rva is not None and hud_off is not None and 'CockpitDataComponent' in resolved_slabs:
            cd_sp, cd_slab = resolved_slabs['CockpitDataComponent']
            expected_hud_vt = mb + hud_vt_rva
            pre_hud = prefetched.get('CockpitHUD') if prefetched else None
            if pre_hud is not None:
                p_va, cand = pre_hud
                if (
                    len(cand) >= hud_off.read_size
                    and struct.unpack_from('<Q', cand, 0)[0] == expected_hud_vt
                    and (not lts_sub_va or struct.unpack_from('<Q', cand, hud_off.lts_ptr_off)[0] == lts_sub_va)
                ):
                    hud_va = p_va
                    hud_buf = cand
                    pre_hud_va = p_va
            cached_hud = self._comp_slot_cache.get('CockpitHUD')
            if hud_buf is None and cached_hud is not None and cached_hud[0] == cd_slab:
                h_off = cached_hud[1]
                try:
                    if use_batch:
                        span_lim = h_off + hud_off.read_size + 0x200
                        owner_slot = mb + cd_sp.pool_rva + cd_sp.slab_offset
                        chunks = _read_batch_chunked(
                            session,
                            [(cd_slab + h_off + off, sz, owner_slot, cd_slab, span_lim) for off, sz in hud_off.subspans],
                        )
                        cand = _assemble_sparse_buffer(hud_off.read_size, hud_off.subspans, chunks) or b''
                    else:
                        cand = session.read(
                            cd_slab + h_off,
                            hud_off.read_size,
                            mb + cd_sp.pool_rva + cd_sp.slab_offset,
                            cd_slab,
                            h_off + hud_off.read_size + 0x200,
                        )
                    if (
                        len(cand) >= hud_off.read_size
                        and struct.unpack_from('<Q', cand, 0)[0] == expected_hud_vt
                        and (not lts_sub_va or struct.unpack_from('<Q', cand, hud_off.lts_ptr_off)[0] == lts_sub_va)
                    ):
                        hud_va = cd_slab + h_off
                        hud_buf = cand
                except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                    _rethrow_if_packet_dead(session, exc)
            if hud_buf is None:
                cd_size = self._read_slab_size(session, mb, cd_sp, cd_slab)
                try:
                    cd_buf_shared = _read_chunked(
                        session,
                        cd_slab,
                        cd_size,
                        mb + cd_sp.pool_rva + cd_sp.slab_offset,
                        cd_slab,
                        cd_size + 0x200,
                    )
                except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                    _rethrow_if_packet_dead(session, exc)
                    cd_buf_shared = b''
                limit = len(cd_buf_shared) - hud_off.read_size
                fallback_off = -1
                for off in range(0, max(0, limit + 1), 8):
                    if struct.unpack_from('<Q', cd_buf_shared, off)[0] != expected_hud_vt:
                        continue
                    if lts_sub_va and struct.unpack_from('<Q', cd_buf_shared, off + hud_off.lts_ptr_off)[0] == lts_sub_va:
                        hud_va = cd_slab + off
                        hud_buf = cd_buf_shared[off:off + hud_off.read_size]
                        self._comp_slot_cache['CockpitHUD'] = (cd_slab, off)
                        break
                    if fallback_off < 0:
                        fallback_off = off
                if hud_buf is None and fallback_off >= 0 and not lts_sub_va:
                    hud_va = cd_slab + fallback_off
                    hud_buf = cd_buf_shared[fallback_off:fallback_off + hud_off.read_size]
                    self._comp_slot_cache['CockpitHUD'] = (cd_slab, fallback_off)

        # 8. CockpitInfoPanelController (vt=0x5320db0) -> 1-hop ShipComputerView alerts + Scaleform res anchor
        ship_computer_view: ShipComputerView | None = None
        if info_vt_rva is not None and 'CockpitDataComponent' in resolved_slabs:
            cd_sp, cd_slab = resolved_slabs['CockpitDataComponent']
            expected_info_vt = mb + info_vt_rva
            near_hud = _INFO_NEAR_HUD_BY_BUILD.get(str(build_id))

            def in_use(va: int) -> bool:
                return near_hud is None or not hud_va or abs(va - hud_va) <= near_hud

            info_va = 0
            info_buf: bytes | None = None
            pre_info_va = 0
            pre_info = prefetched.get('CockpitInfoPanelController') if prefetched else None
            if pre_info is not None:
                p_va, cand_i = pre_info
                if (
                    len(cand_i) >= _INFO_CTRL_READ_SIZE
                    and struct.unpack_from('<Q', cand_i, 0)[0] == expected_info_vt
                    and in_use(p_va)
                ):
                    info_va = p_va
                    info_buf = cand_i
                    pre_info_va = p_va
            cached_info = self._comp_slot_cache.get('CockpitInfoPanelController')
            if (
                info_buf is None
                and cached_info is not None
                and cached_info[0] == cd_slab
                and in_use(cd_slab + cached_info[1])
            ):
                i_off = cached_info[1]
                try:
                    if use_batch:
                        span_lim = i_off + _INFO_CTRL_READ_SIZE + 0x200
                        owner_slot = mb + cd_sp.pool_rva + cd_sp.slab_offset
                        chunks_i = _read_batch_chunked(
                            session,
                            [(cd_slab + i_off + off, sz, owner_slot, cd_slab, span_lim) for off, sz in _INFO_CTRL_SUBSPANS],
                        )
                        cand_i = _assemble_sparse_buffer(_INFO_CTRL_READ_SIZE, _INFO_CTRL_SUBSPANS, chunks_i) or b''
                    else:
                        cand_i = session.read(
                            cd_slab + i_off,
                            _INFO_CTRL_READ_SIZE,
                            mb + cd_sp.pool_rva + cd_sp.slab_offset,
                            cd_slab,
                            i_off + _INFO_CTRL_READ_SIZE + 0x200,
                        )
                    if len(cand_i) >= _INFO_CTRL_READ_SIZE and struct.unpack_from('<Q', cand_i, 0)[0] == expected_info_vt:
                        info_va = cd_slab + i_off
                        info_buf = cand_i
                except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                    _rethrow_if_packet_dead(session, exc)
            if info_buf is None:
                if cd_buf_shared is None:
                    cd_size = self._read_slab_size(session, mb, cd_sp, cd_slab)
                    try:
                        cd_buf_shared = _read_chunked(
                            session,
                            cd_slab,
                            cd_size,
                            mb + cd_sp.pool_rva + cd_sp.slab_offset,
                            cd_slab,
                            cd_size + 0x200,
                        )
                    except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                        _rethrow_if_packet_dead(session, exc)
                        cd_buf_shared = b''
                limit_i = len(cd_buf_shared) - _INFO_CTRL_READ_SIZE
                for off in range(0, max(0, limit_i + 1), 8):
                    if struct.unpack_from('<Q', cd_buf_shared, off)[0] == expected_info_vt and in_use(cd_slab + off):
                        info_va = cd_slab + off
                        info_buf = cd_buf_shared[off:off + _INFO_CTRL_READ_SIZE]
                        self._comp_slot_cache['CockpitInfoPanelController'] = (cd_slab, off)
                        break

            if info_buf is not None and len(info_buf) >= _INFO_CTRL_READ_SIZE:
                nav_a = max(0, int(struct.unpack_from('<i', info_buf, _INFO_NAV_ALERT_OFF)[0]))
                prox_a = max(0, int(struct.unpack_from('<i', info_buf, _INFO_PROX_ALERT_OFF)[0]))
                mis_a = max(0, int(struct.unpack_from('<i', info_buf, _INFO_MISSILE_ALERT_OFF)[0]))
                torp_a = int(struct.unpack_from('<I', info_buf, _INFO_TORPEDO_ALERT_OFF)[0])
                limp_a = int(struct.unpack_from('<I', info_buf, _INFO_LIMPET_ALERT_OFF)[0])
                heat_a = max(0, int(struct.unpack_from('<i', info_buf, _INFO_HEAT_ALERT_OFF)[0]))
                flt_a = int(struct.unpack_from('<I', info_buf, _INFO_FLIGHT_ALERT_OFF)[0])
                ls_a = max(0, int(struct.unpack_from('<i', info_buf, _INFO_LIFE_SUPPORT_ALARM_OFF)[0]))
                ls_s = _clean_float(
                    struct.unpack_from('<f', info_buf, _INFO_LIFE_SUPPORT_FAILURE_S_OFF)[0],
                    min_v=0.0,
                    max_v=86400.0,
                )
                leave_a = max(0, int(struct.unpack_from('<i', info_buf, _INFO_LEAVING_SCENARIO_OFF)[0]))
                danger_v = struct.unpack_from('<i', info_buf, _INFO_DANGER_VISIBLE_OFF)[0] != 0

                # Sanity bounds against uninitialized garbage
                if nav_a > 16:
                    nav_a = 0
                if prox_a > 16:
                    prox_a = 0
                if mis_a > 16:
                    mis_a = 0
                if torp_a > 16:
                    torp_a = 0
                if limp_a > 16:
                    limp_a = 0
                if heat_a > 16:
                    heat_a = 0
                if flt_a > 16:
                    flt_a = 0
                if ls_a > 16:
                    ls_a = 0
                if leave_a > 16:
                    leave_a = 0

                # Direct 1-hop CockpitInfoPanelApp Scaleform resource pointer via scaleform_bridge (+0x158 -> +0x08)
                res_addr = 0
                res_owner_slot = 0
                bridge_ptr = struct.unpack_from('<Q', info_buf, _INFO_BRIDGE_PTR_OFF)[0]
                if info_bridge_vt_rva is not None and _is_plausible_user_ptr(bridge_ptr):
                    b_raw = b''
                    if pre_info_va and info_va == pre_info_va and prefetched_dep and 'bridge_raw' in prefetched_dep:
                        b_raw = prefetched_dep['bridge_raw'][0]
                    if len(b_raw) < 0x10:
                        try:
                            b_raw = session.read(bridge_ptr, 0x18, info_va + _INFO_BRIDGE_PTR_OFF, bridge_ptr, 0x40)
                        except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                            _rethrow_if_packet_dead(session, exc)
                            b_raw = b''
                    if len(b_raw) >= 0x10:
                        b_vt = struct.unpack_from('<Q', b_raw, 0)[0]
                        if b_vt == mb + info_bridge_vt_rva:
                            cand_res = struct.unpack_from('<Q', b_raw, _INFO_BRIDGE_RES_PTR_OFF)[0]
                            if _is_plausible_user_ptr(cand_res):
                                res_addr = cand_res
                                res_owner_slot = bridge_ptr + _INFO_BRIDGE_RES_PTR_OFF

                # Optional pending C++ message queue at +0x1C8 (empty in steady state: 0 extra reads)
                pending_msgs: list[str] = []
                head_va = info_va + _INFO_MSG_LIST_HEAD_OFF
                cur_node = struct.unpack_from('<Q', info_buf, _INFO_MSG_LIST_HEAD_OFF)[0]
                cur_owner = head_va
                seen_nodes: set[int] = set()
                while (
                    cur_node != head_va
                    and _is_plausible_user_ptr(cur_node)
                    and cur_node not in seen_nodes
                    and len(seen_nodes) < _INFO_MSG_MAX_PENDING
                ):
                    seen_nodes.add(cur_node)
                    try:
                        nb = session.read(cur_node, 0x48, cur_owner, cur_node, 0x80)
                    except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                        _rethrow_if_packet_dead(session, exc)
                        break
                    if len(nb) < 0x30:
                        break
                    nxt_node = struct.unpack_from('<Q', nb, 0)[0]
                    str_reqs = [
                        (cur_node + s_off, struct.unpack_from('<Q', nb, s_off)[0], 128)
                        for s_off in (0x18, 0x20, 0x28)
                    ]
                    parts_m: list[str] = []
                    for raw_s in _read_cobra_ref_strings_batch(session, str_reqs):
                        s_val = _clean_ship_computer_msg(raw_s)
                        if s_val and s_val not in parts_m:
                            parts_m.append(s_val)
                    if parts_m:
                        pending_msgs.append(' - '.join(parts_m))
                    cur_owner = cur_node
                    cur_node = nxt_node

                native_now = time.monotonic() if now_mono is None else float(now_mono)
                self._native_sc_alerts = {
                    'navigation_alert': nav_a,
                    'proximity_alert': prox_a,
                    'missile_alert': mis_a,
                    'torpedo_alert': torp_a,
                    'limpet_alert': limp_a,
                    'heat_alert_level': heat_a,
                    'flight_alert': flt_a,
                    'life_support_alarm': ls_a,
                    'life_support_failure_s': ls_s if ls_a > 0 else None,
                    'leaving_scenario_alert': leave_a,
                    'danger_indicator_visible': danger_v,
                }
                self._native_sc_alerts_mono = native_now

                prev_sc = self._latest.ship_computer if self._latest is not None else None
                prev_raw = prev_sc.raw_snapshot if prev_sc is not None else None
                prev_raw_ls_vis = bool(getattr(prev_raw, 'life_support_visible', False))
                prev_raw_ls_time = getattr(prev_raw, 'life_support_time', None) if prev_raw_ls_vis else None
                cur_ls_time = (
                    (_format_life_support_mmss(ls_s) if ls_a > 0 else None)
                    or prev_raw_ls_time
                )
                ship_computer_view = ShipComputerView(
                    navigation_alert=nav_a,
                    proximity_alert=prox_a,
                    missile_alert=mis_a,
                    torpedo_alert=torp_a,
                    limpet_alert=limp_a,
                    heat_alert_level=heat_a,
                    flight_alert=flt_a,
                    life_support_alarm=ls_a if ls_a > 0 else (1 if prev_raw_ls_vis else 0),
                    life_support_failure_s=ls_s if ls_a > 0 else None,
                    leaving_scenario_alert=leave_a,
                    danger_indicator_visible=danger_v,
                    info_panel_res_addr=res_addr,
                    info_panel_res_owner_slot=res_owner_slot,
                    pending_native_messages=tuple(pending_msgs),
                    recent_messages=tuple(self._ship_computer_messages),
                    new_log_entries=prev_sc.new_log_entries if prev_sc else (),
                    log_last_index=prev_sc.log_last_index if prev_sc else None,
                    log_num_added=prev_sc.log_num_added if prev_sc else None,
                    middle_notification=prev_sc.middle_notification if prev_sc else None,
                    right_notification=prev_sc.right_notification if prev_sc else None,
                    alarm_text=prev_sc.alarm_text if prev_sc else None,
                    flight_alarm_text=prev_sc.flight_alarm_text if prev_sc else None,
                    generic_message=prev_sc.generic_message if prev_sc else None,
                    life_support_time=cur_ls_time,
                    life_support_label=(
                        prev_sc.life_support_label
                        if (prev_sc is not None and (ls_a > 0 or prev_raw_ls_vis))
                        else None
                    ),
                    objectives=prev_sc.objectives if prev_sc else (),
                    headlocked_text=prev_sc.headlocked_text if prev_sc else None,
                    raw_snapshot=prev_raw,
                )

        if lts is not None or hud_buf is not None:
            target_name = ''
            target_system = ''
            target_type_token = ''
            distance_m: float | None = None
            compass_mode = 1
            cruise_approach = False
            safe_disengage = False
            target_closing = False
            cruise_dist_m: float | None = None
            cruise_dist_min_m: float | None = None
            cruise_dist_max_m: float | None = None
            cruise_speed_m_s: float | None = None
            cruise_speed_max_m_s: float | None = None

            if hud_buf is not None and hud_off is not None:
                compass_mode = int(struct.unpack_from('<i', hud_buf, hud_off.compass_mode_off)[0])
                name_ptr = struct.unpack_from('<Q', hud_buf, hud_off.target_name_off)[0]
                sys_ptr = struct.unpack_from('<Q', hud_buf, hud_off.target_system_off)[0]
                dist_ptr = struct.unpack_from('<Q', hud_buf, hud_off.target_dist_str_off)[0]
                tok_ptr = struct.unpack_from('<Q', hud_buf, hud_off.target_type_token_off)[0]
                if (
                    pre_hud_va
                    and hud_va == pre_hud_va
                    and prefetched_dep
                    and any(k in prefetched_dep for k in ('hud_name', 'hud_sys', 'hud_dist', 'hud_tok'))
                ):
                    target_name = _decode_cobra_ref_string_raw(prefetched_dep['hud_name'][0], 108) if 'hud_name' in prefetched_dep else ''
                    raw_sys = _decode_cobra_ref_string_raw(prefetched_dep['hud_sys'][0], 108) if 'hud_sys' in prefetched_dep else ''
                    dist_raw = _decode_cobra_ref_string_raw(prefetched_dep['hud_dist'][0], 108) if 'hud_dist' in prefetched_dep else ''
                    target_type_token = _decode_cobra_ref_string_raw(prefetched_dep['hud_tok'][0], 108) if 'hud_tok' in prefetched_dep else ''
                else:
                    target_name, raw_sys, dist_raw, target_type_token = _read_cobra_ref_strings_batch(
                        session,
                        [
                            (hud_va + hud_off.target_name_off, name_ptr, 108),
                            (hud_va + hud_off.target_system_off, sys_ptr, 108),
                            (hud_va + hud_off.target_dist_str_off, dist_ptr, 108),
                            (hud_va + hud_off.target_type_token_off, tok_ptr, 108),
                        ],
                    )
                target_system = _parse_system_name_token(raw_sys)
                distance_m = _parse_distance_token_m(dist_raw)

                cruise_approach = bool(decode_cobra_xor_bool(hud_buf, hud_off.cruise_approach_off))
                target_closing = bool(decode_cobra_xor_bool(hud_buf, hud_off.safe_disengage_off))
                cruise_dist_min_m = _clean_opt_float(decode_cobra_xor_float(hud_buf, hud_off.cruise_dist_min_off), min_v=0.0, max_v=1e18)
                cruise_dist_max_m = _clean_opt_float(decode_cobra_xor_float(hud_buf, hud_off.cruise_dist_max_off), min_v=0.0, max_v=1e18)
                cruise_speed_max_m_s = _clean_opt_float(decode_cobra_xor_float(hud_buf, hud_off.cruise_speed_max_off), min_v=0.0, max_v=1e15)
                cruise_dist_m = _clean_opt_float(decode_cobra_xor_float(hud_buf, hud_off.cruise_dist_off), min_v=0.0, max_v=1e18)
                cruise_speed_m_s = _clean_opt_float(decode_cobra_xor_float(hud_buf, hud_off.cruise_speed_off), min_v=0.0, max_v=1e15)
                safe_disengage = bool(
                    cruise_approach
                    and cruise_dist_m is not None
                    and cruise_dist_max_m is not None
                    and cruise_dist_max_m > 0.0
                    and cruise_dist_m <= cruise_dist_max_m
                    and cruise_speed_m_s is not None
                    and cruise_speed_max_m_s is not None
                    and cruise_speed_max_m_s > 0.0
                    and cruise_speed_m_s <= cruise_speed_max_m_s
                )

            nav_target_view = ShipNavTargetView(
                locked_target_id=locked_id,
                system_target_count=sys_target_count,
                target_name=target_name,
                target_system=target_system,
                target_type_code=lt_type_code,
                target_type_name=LOCATION_TARGET_TYPE_NAMES.get(lt_type_code, f'type_{lt_type_code}') if lt_type_code is not None else '',
                target_type_token=target_type_token,
                body_address=lt_body_addr,
                target_radius_m=lt_radius_m,
                distance_m=distance_m,
                compass_mode=compass_mode,
                compass_mode_name=COMPASS_MODE_NAMES.get(compass_mode, f'mode_{compass_mode}'),
                cruise_approach_active=cruise_approach,
                safe_disengage_ready=safe_disengage,
                target_closing_or_aligned=target_closing,
                cruise_dist_m=cruise_dist_m if cruise_approach else None,
                cruise_dist_min_m=cruise_dist_min_m if cruise_approach else None,
                cruise_dist_max_m=cruise_dist_max_m if cruise_approach else None,
                cruise_speed_m_s=cruise_speed_m_s if cruise_approach else None,
                cruise_speed_max_m_s=cruise_speed_max_m_s if cruise_approach else None,
            )
        return nav_target_view, ship_computer_view
