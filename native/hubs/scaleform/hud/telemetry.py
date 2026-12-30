"""Read-only Scaleform CockpitGaugePanelApp HUD telemetry reader."""
from __future__ import annotations

import math
import re
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.hubs.scaleform.constants import TEXT_INSTANCE_VTABLE, is_scaleform_build_supported
from native.collector.packet_session import Limits, identity_key, number
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform.watch_reads import ModuleWatchReads
from native.hubs.scaleform.memory import (
    _AS3_DISPLAY_INSTANCE_VTABLES,
    _AS3_USER_LIMIT,
    _cached_class_name,
    _display_node_with_name,
    _read_field_fast as _orig_read_field_fast,
    _read_many_chunked,
    _read_number_field,
    _read_reference_fast as _orig_read_reference_fast,
    _resolve_slot_offset,
)
from native.hubs.scaleform.dom import (
    _clean_hud_text,
    _clean_percent_text,
    _collect_named_texts,
    _collect_subcomponent_texts,
    _display_node_for_ref,
    _pick_first_text,
    _read_first_line_text_ref,
    _read_multiline_text_ref,
    _read_text_ref as _orig_read_text_ref,
)
from native.hubs.scaleform.focus_format import _clean_text_token
from native.hubs.scaleform.hud._fast_root import (
    _batch_fields,
    _batch_refs,
    capture_hud_fast_entry,
    validate_hud_roots_fast,
)
from native.hubs.scaleform.models import HudTelemetrySnapshot, UIReadAborted, UISessionCache
from native.hubs.scaleform.resources import (
    _finish_packet,
    _read_registered_resources_fast,
    _read_resource_chain_fast,
    _sort_resources_for_class,
    _validate_group_non_target_holders,
)
from native.hubs.scaleform.scheduler_discovery import read_ui_scheduler_components

_read_field_fast = _orig_read_field_fast
_read_reference_fast = _orig_read_reference_fast
_read_text_ref = _orig_read_text_ref


def _batch_text_refs(
    graph: DiscoveryPacket,
    item: dict | None,
    field_names: tuple[str, ...] | list[str],
    cache: UISessionCache | None,
) -> dict[str, str | None]:
    """Batch-read multiple TextField/Label references on one owner, preserving _read_text_ref seams."""
    names = tuple(field_names)
    if not names:
        return {}
    if (_read_text_ref is not _orig_read_text_ref
            or _read_reference_fast is not _orig_read_reference_fast):
        return {name: _read_text_ref(graph, item, name, cache) for name in names}
    io = getattr(graph, 'io', None)
    base = getattr(graph, 'base', None)
    if (item is None or io is None or type(base) is not int or not base
            or not hasattr(graph, 'instance') or not hasattr(graph, 'ensure_catalog')
            or len(names) <= 1 or not callable(getattr(io, 'read_many', None))):
        return {name: _read_text_ref(graph, item, name, cache) for name in names}

    results: dict[str, str | None] = {name: None for name in names}
    s, owner_slot = item['as3'], item['owner_slot']
    to_read: list[tuple[str, int, tuple[int, int, int, int, int]]] = []
    for name in names:
        off = _resolve_slot_offset(graph, item, name, 'reference_wrapper', cache)
        if off is not None:
            to_read.append((name, off, (s + off, 8, owner_slot, s, off + 8)))
    if not to_read:
        return results

    try:
        raws = _read_many_chunked(io, tuple(e[2] for e in to_read))
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return {name: _read_text_ref(graph, item, name, cache) for name in names}

    non_null: list[tuple[str, int, int]] = []
    for (name, off, _key), raw in zip(to_read, raws):
        if len(raw) == 8:
            child = struct.unpack('<Q', raw)[0]
            if child and not (child & 3) and 0 < child < _AS3_USER_LIMIT:
                non_null.append((name, child, s + off))
    if not non_null:
        return results

    try:
        vt_raws = _read_many_chunked(io, tuple((child, 8, slot, child, 0x90) for _n, child, slot in non_null))
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return {name: _read_text_ref(graph, item, name, cache) for name in names}
    if len(vt_raws) != len(non_null):
        return {name: _read_text_ref(graph, item, name, cache) for name in names}

    for (name, child, slot), vt_raw in zip(non_null, vt_raws):
        if len(vt_raw) != 8:
            continue
        vt_rva = struct.unpack('<Q', vt_raw)[0] - base
        if vt_rva == TEXT_INSTANCE_VTABLE:
            is_text = True
        elif vt_rva in _AS3_DISPLAY_INSTANCE_VTABLES:
            is_text = False
        else:
            continue
        try:
            ref = graph.instance(child, slot, text=is_text)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            continue
        if ref.get('own_visible') is False:
            continue
        if isinstance(ref.get('text'), str) and ref['text'].strip():
            results[name] = _clean_hud_text(ref['text'])
            continue
        node = _display_node_for_ref(graph, ref)
        if node is None:
            continue
        if node.get('kind') == 'text':
            try:
                results[name] = _clean_hud_text(graph.menu.text(node))
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                pass
            continue
        for _n, val in _collect_named_texts(graph, node, max_nodes=8):
            cleaned = _clean_hud_text(val)
            if cleaned:
                results[name] = cleaned
                break
    return results


HUD_TELEMETRY_ROOTS = frozenset({'CockpitGaugePanelApp', 'TargetSightsApp'})
_GAUGE_HUD_APP_CLASSES = frozenset({'CockpitGaugePanelApp'})
_SHIELD_STATE_CODE_MAP: dict[int, str] = {
    -2: 'off',         # SHIELDS_NONE
    -1: 'off',         # SHIELDS_TURNED_OFF
    0: 'active',       # SHIELDS_ACTIVE
    1: 'off',          # SHIELDS_OFFLINE
    2: 'recharging',   # SHIELDS_RECHARGING
    3: 'overcharge',   # SHIELDS_OVERCHARGE
    4: 'active',       # SHIELDS_ONLINE
}


_UNSET = object()


def _read_target_shields_state(
    graph: DiscoveryPacket,
    content: dict,
    cache: UISessionCache | None = None,
    *,
    ts_sub: Any = _UNSET,
) -> tuple[str | None, int | None]:
    """Read target shield state ('active'|'recharging'|'off'|'overcharge') and optional percentage."""
    if ts_sub is _UNSET:
        ts_sub = _read_reference_fast(graph, content, 'targetShields', cache)
    if ts_sub is None or ts_sub.get('own_visible') is False:
        return None, None
    # VesselShields wraps components::Shields in .shields; unwrap if present.
    inner = _read_reference_fast(graph, ts_sub, 'shields', cache)
    sh_obj = inner if (inner is not None and inner.get('own_visible') is not False) else ts_sub

    state: str | None = None
    pct: int | None = None

    # 1. Label fields on components::Shields
    sh_texts = _batch_text_refs(
        graph, sh_obj, ('percentageLabelField', 'rechargingLabelField', 'offLabelField'), cache,
    )
    pct_txt = sh_texts.get('percentageLabelField')
    if pct_txt:
        pval = _parse_percent_value(pct_txt)
        if pval is not None:
            pct = max(0, min(100, int(round(pval))))
            state = 'active'
    rec_txt = sh_texts.get('rechargingLabelField')
    if rec_txt:
        state = 'recharging'
        if pct is None:
            pval = _parse_percent_value(rec_txt)
            if pval is not None:
                pct = max(0, min(100, int(round(pval))))
    off_txt = sh_texts.get('offLabelField')
    if off_txt and state is None:
        state = 'off'

    # 2. Active shield clip sub-clips (Shields1/2/4/6: overcharge/active/recharging/off)
    if state is None:
        clip = _read_reference_fast(graph, sh_obj, '_currentShieldClip', cache)
        if clip is None or clip.get('own_visible') is False:
            cands = _batch_refs(
                graph, sh_obj, ('shields1', 'shields2', 'shields4', 'shields6'),
                cache, single_fn=_read_reference_fast,
            )
            for cname in ('shields1', 'shields2', 'shields4', 'shields6'):
                cand = cands.get(cname)
                if cand is not None and cand.get('own_visible') is True:
                    clip = cand
                    break
        if clip is not None and clip.get('own_visible') is not False:
            sub_refs = _batch_refs(
                graph, clip, ('overcharge', 'active', 'recharging', 'off'),
                cache, single_fn=_read_reference_fast,
            )
            for sub_name, st_label in (
                ('overcharge', 'overcharge'),
                ('active', 'active'),
                ('recharging', 'recharging'),
                ('off', 'off'),
            ):
                sub_ref = sub_refs.get(sub_name)
                if sub_ref is not None and sub_ref.get('own_visible') is True:
                    state = st_label
                    break

    # 3. Direct ShieldPart scalar slots if exposed on the object
    if state is None or pct is None:
        sh_specs: list[tuple[str, str]] = []
        if state is None:
            sh_specs.append(('currShieldState', 'int32'))
        if pct is None:
            sh_specs.append(('currShieldValue', 'number'))
        sh_vals = _batch_fields(
            graph, sh_obj, tuple(sh_specs), cache,
            single_fn=_read_field_fast, number_fn=_read_number_field,
        )
        if state is None:
            st_code = sh_vals.get('currShieldState')
            if type(st_code) is int and st_code in _SHIELD_STATE_CODE_MAP:
                state = _SHIELD_STATE_CODE_MAP[st_code]
        if pct is None:
            raw_val = sh_vals.get('currShieldValue')
            if isinstance(raw_val, (int, float)) and math.isfinite(raw_val) and 0.0 <= raw_val <= 100.0:
                pct = int(round(raw_val * 100.0)) if raw_val <= 1.0 else int(round(raw_val))

    return state, pct


def _read_target_combat_details(
    graph: DiscoveryPacket,
    content: dict,
    cache: UISessionCache | None = None,
    *,
    content_refs: dict[str, dict | None] | None = None,
) -> tuple[str | None, int | None, str | None, tuple[str, ...], str | None, str | None, str | None]:
    """Read target shields, hull, info lines, subtarget module health, and legal plate."""
    ts_sub = content_refs.get('targetShields') if content_refs is not None else _UNSET
    t_sh_state, t_sh_pct = _read_target_shields_state(graph, content, cache, ts_sub=ts_sub)

    # Target hull indicator (components::TargetHullIndicator extends components::HullIndicator)
    t_hull_text: str | None = None
    th_sub = (
        content_refs.get('targetHullIndicator') if content_refs is not None
        else _read_reference_fast(graph, content, 'targetHullIndicator', cache)
    )
    if th_sub is not None and th_sub.get('own_visible') is not False:
        raw_th = _read_text_ref(graph, th_sub, '_valueField', cache)
        if raw_th is None:
            _th, th_texts = _collect_subcomponent_texts(graph, content, 'targetHullIndicator', cache, max_nodes=12)
            raw_th = (
                _pick_first_text(th_texts, 'valueField')
                or next((v for _n, v in th_texts if '%' in v), None)
            )
        t_hull_text = _clean_percent_text(raw_th)
        if t_hull_text is None:
            hp_num = _read_number_field(graph, th_sub, '_hullPercent', cache)
            if hp_num is not None and 0.0 <= hp_num <= 100.0:
                pct_i = int(round(hp_num * 100.0)) if hp_num <= 1.0 else int(round(hp_num))
                t_hull_text = f'{pct_i}%'

    # Target panel info lines & moduleHealth
    t_info_lines: list[str] = []
    t_mod_name: str | None = None
    t_mod_health: str | None = None
    tgt_sub = (
        content_refs.get('targetPanel') if content_refs is not None
        else _read_reference_fast(graph, content, 'targetPanel', cache)
    )
    if tgt_sub is not None and tgt_sub.get('own_visible') is not False:
        for ln in _read_multiline_text_ref(graph, tgt_sub, 'info', cache):
            if ln not in t_info_lines:
                t_info_lines.append(ln)
        tgt_sub_refs = _batch_refs(
            graph, tgt_sub, ('infoContainerDefault', 'infoContainerXeno', 'moduleHealth'),
            cache, single_fn=_read_reference_fast,
        )
        icd_sub = tgt_sub_refs.get('infoContainerDefault')
        if icd_sub is not None and icd_sub.get('own_visible') is not False:
            for ln in _read_multiline_text_ref(graph, icd_sub, 'info', cache):
                if ln not in t_info_lines:
                    t_info_lines.append(ln)
            anon = _read_text_ref(graph, icd_sub, 'anonymousAccess', cache)
            if anon and anon not in t_info_lines:
                t_info_lines.append(anon)
        if not t_info_lines:
            icx_sub = tgt_sub_refs.get('infoContainerXeno')
            if icx_sub is not None and icx_sub.get('own_visible') is not False:
                for fld in ('basicScanText', 'info'):
                    for ln in _read_multiline_text_ref(graph, icx_sub, fld, cache):
                        if ln not in t_info_lines:
                            t_info_lines.append(ln)

        sys_targeted = _read_field_fast(graph, tgt_sub, '_systemTargeted', 'boolean', cache)
        if sys_targeted is not False:
            mh_sub = tgt_sub_refs.get('moduleHealth')
            if (mh_sub is None or mh_sub.get('own_visible') is False) and icd_sub is not None and icd_sub.get('own_visible') is not False:
                mh_sub = _read_reference_fast(graph, icd_sub, 'moduleHealth', cache)
            if mh_sub is not None and mh_sub.get('own_visible') is not False:
                mh_texts = _batch_text_refs(graph, mh_sub, ('moduleName', 'sysHealthNum'), cache)
                t_mod_name = mh_texts.get('moduleName')
                t_mod_health = _clean_percent_text(mh_texts.get('sysHealthNum'))

    # Legal plate (legalPlate.content.status)
    legal_text: str | None = None
    lp_sub = (
        content_refs.get('legalPlate') if content_refs is not None
        else _read_reference_fast(graph, content, 'legalPlate', cache)
    )
    if lp_sub is not None and lp_sub.get('own_visible') is not False:
        lpc_sub = _read_reference_fast(graph, lp_sub, 'content', cache)
        if lpc_sub is not None and lpc_sub.get('own_visible') is not False:
            legal_text = _read_text_ref(graph, lpc_sub, 'status', cache)
        if legal_text is None:
            legal_text = _read_text_ref(graph, lp_sub, 'status', cache)

    return t_sh_state, t_sh_pct, t_hull_text, tuple(t_info_lines), t_mod_name, t_mod_health, legal_text


def _read_target_mining_details(
    graph: DiscoveryPacket,
    content: dict,
    cache: UISessionCache | None = None,
    *,
    tgt_sub: Any = _UNSET,
) -> tuple[
    bool,
    float | None,
    bool,
    float | None,
    int | None,
    str | None,
    str | None,
    str | None,
    str | None,
    str | None,
    str | None,
    str | None,
    bool | None,
    str | None,
]:
    """Read visibility-gated TargetPanel.miningInfoContainer and DisplacementMissileMiniGame state."""
    empty = (False, None, False, None, None, None, None, None, None, None, None, None, None, None)
    if tgt_sub is _UNSET:
        tgt_sub = _read_reference_fast(graph, content, 'targetPanel', cache)
    if tgt_sub is None or tgt_sub.get('own_visible') is False:
        return empty

    mc_sub = _read_reference_fast(graph, tgt_sub, 'miningInfoContainer', cache)
    if mc_sub is None or mc_sub.get('own_visible') is not True:
        return empty

    mining_active = True
    mining_progress: float | None = None
    mp_val = _read_number_field(graph, mc_sub, '_miningProgress', cache)
    if isinstance(mp_val, (int, float)) and not isinstance(mp_val, bool) and math.isfinite(mp_val) and 0.0 <= mp_val <= 100.0:
        mining_progress = round(float(mp_val), 4)

    mining_minigame_active = False
    mining_minigame_progress: float | None = None
    mining_drill_state: int | None = None
    mining_minigame_header: str | None = None
    mining_minigame_footer: str | None = None
    mining_density_header: str | None = None
    mining_quality_header: str | None = None
    mining_drill_controls: str | None = None
    mining_prep_header: str | None = None
    mining_prep_description: str | None = None
    mining_extraction_succeeded: bool | None = None
    mining_extraction_text: str | None = None

    dm_sub = _read_reference_fast(graph, mc_sub, '_displacementMissileMiniGame', cache)
    if dm_sub is not None and dm_sub.get('own_visible') is True:
        mining_minigame_active = True
        dm_vals = _batch_fields(
            graph,
            dm_sub,
            (('_currentProgress', 'number'), ('_currentDrillState', 'uint32')),
            cache,
            single_fn=_read_field_fast,
            number_fn=_read_number_field,
        )
        cur_prog = dm_vals.get('_currentProgress')
        if (isinstance(cur_prog, (int, float)) and not isinstance(cur_prog, bool)
                and math.isfinite(cur_prog) and 0.0 <= cur_prog <= 100.0):
            mining_minigame_progress = round(float(cur_prog), 4)
        drill_st = dm_vals.get('_currentDrillState')
        if type(drill_st) is int and drill_st in (0, 1):
            mining_drill_state = drill_st

        dm_texts = _batch_text_refs(
            graph,
            dm_sub,
            (
                'headerLabel',
                'footerLabel',
                'densityHeaderLabel',
                'qualityHeaderLabel',
                'drillControlsLabel',
                'miningPreparationHeaderLabel',
                'miningPreparationDescriptionLabel',
            ),
            cache,
        )
        mining_minigame_header = dm_texts.get('headerLabel')
        mining_minigame_footer = dm_texts.get('footerLabel')
        mining_density_header = dm_texts.get('densityHeaderLabel')
        mining_quality_header = dm_texts.get('qualityHeaderLabel')
        mining_drill_controls = dm_texts.get('drillControlsLabel')
        mining_prep_header = dm_texts.get('miningPreparationHeaderLabel')
        mining_prep_description = dm_texts.get('miningPreparationDescriptionLabel')

        anim_refs = _batch_refs(
            graph,
            dm_sub,
            ('resourceExtractionSuccesfulAnim', 'resourceExtractionFailedAnim'),
            cache,
            single_fn=_read_reference_fast,
        )
        succ_ref = anim_refs.get('resourceExtractionSuccesfulAnim')
        fail_ref = anim_refs.get('resourceExtractionFailedAnim')
        if succ_ref is not None and succ_ref.get('own_visible') is True:
            mining_extraction_succeeded = True
            mining_extraction_text = _read_text_ref(graph, succ_ref, 'text', cache)
        elif fail_ref is not None and fail_ref.get('own_visible') is True:
            mining_extraction_succeeded = False
            mining_extraction_text = _read_text_ref(graph, fail_ref, 'text', cache)

    return (
        mining_active,
        mining_progress,
        mining_minigame_active,
        mining_minigame_progress,
        mining_drill_state,
        mining_minigame_header,
        mining_minigame_footer,
        mining_density_header,
        mining_quality_header,
        mining_drill_controls,
        mining_prep_header,
        mining_prep_description,
        mining_extraction_succeeded,
        mining_extraction_text,
    )



def _parse_percent_value(text: str | None) -> float | None:
    if not isinstance(text, str):
        return None
    m = re.search(r'([0-9]+(?:\.[0-9]+)?)\s*%', text)
    return float(m.group(1)) if m else None


def _sort_gauge_resources(rows: list[dict], cache: UISessionCache | None) -> list[dict]:
    return _sort_resources_for_class(rows, cache, 'CockpitGaugePanelApp')


def read_hud_telemetry(
    session,
    *,
    game: dict,
    topic: str = 'all',
    cache: UISessionCache | None = None,
    limits: Limits | None = None,
) -> HudTelemetrySnapshot | None:
    """Read live cockpit HUD telemetry (speed, throttle, heat, shields, hull, target distance).

    Uses direct AS3 child references on ``CockpitGaugePanelApp._content`` (skipping
    heavy animated bar / reticle walks) and scopes reads to ``topic`` so packets
    complete in ~25-80ms and pass ``end_retry`` cleanly even while speed and
    distance update every frame in flight.
    """
    if identity_key(session.game) != identity_key(game) or not is_scaleform_build_supported(session.build_id):
        raise ValueError('scaleform_hud_identity_mismatch')

    if cache is not None and cache.module_base != session.module_base:
        cache.clear(session.module_base)

    need_speed = topic in ('all', 'speed', 'summary')
    need_distance = topic in ('all', 'distance', 'summary')
    need_target_combat = topic in ('all', 'combat', 'target')
    need_mining = topic in ('all', 'mining', 'target')
    need_target_summary = need_distance or need_target_combat or need_mining
    need_vitals = topic in ('all', 'vitals')
    need_heat = topic in ('all', 'vitals', 'summary')
    need_docking = topic in ('all', 'summary', 'docking')

    limits = limits or Limits(max_requests=4000, max_seconds=2.0, max_nodes=512, max_depth=24, max_children=256)
    io = ModuleWatchReads(session, limits, emit=None)
    io.pending_late_texts = []
    io.pending_text_validators = []

    if getattr(session, 'supports_fast_packet', False) is True:
        session.begin(limits.max_requests, math.ceil(limits.max_seconds * 1000), fast=True)
    else:
        session.begin(limits.max_requests, math.ceil(limits.max_seconds * 1000))
    found_gauge = False
    speed_text: str | None = None
    throttle_desired: float | None = None
    heat_text: str | None = None
    shield_text: str | None = None
    hull_text: str | None = None
    target_panel_name: str | None = None
    target_panel_type: str | None = None
    target_panel_dist: str | None = None
    cruise_name: str | None = None
    cruise_dist: str | None = None
    cruise_speed: str | None = None
    cruise_align: str | None = None
    location_name: str | None = None
    heat_warning = False
    hull_warning = False
    fsd_cooldown_hud = False
    docking_info_text: str | None = None
    docking_speed_text: str | None = None
    docking_speed_correct: bool | None = None
    docking_speed_too_fast: bool | None = None
    target_shield_state: str | None = None
    target_shield_pct: int | None = None
    target_hull_text: str | None = None
    target_info_lines: tuple[str, ...] = ()
    target_module_name: str | None = None
    target_module_health: str | None = None
    legal_plate_text: str | None = None
    mining_active = False
    mining_progress: float | None = None
    mining_minigame_active = False
    mining_minigame_progress: float | None = None
    mining_drill_state: int | None = None
    mining_minigame_header: str | None = None
    mining_minigame_footer: str | None = None
    mining_density_header: str | None = None
    mining_quality_header: str | None = None
    mining_drill_controls: str | None = None
    mining_prep_header: str | None = None
    mining_prep_description: str | None = None
    mining_extraction_succeeded: bool | None = None
    mining_extraction_text: str | None = None
    packet_end = None
    failed = False

    def _read_gauge_root(graph: DiscoveryPacket, root: dict) -> None:
        nonlocal speed_text, throttle_desired, heat_text, shield_text, hull_text
        nonlocal target_panel_name, target_panel_type, target_panel_dist
        nonlocal cruise_name, cruise_dist, cruise_speed, cruise_align, location_name
        nonlocal heat_warning, hull_warning, fsd_cooldown_hud
        nonlocal docking_info_text, docking_speed_text, docking_speed_correct, docking_speed_too_fast
        nonlocal target_shield_state, target_shield_pct, target_hull_text, target_info_lines
        nonlocal target_module_name, target_module_health, legal_plate_text
        nonlocal mining_active, mining_progress, mining_minigame_active
        nonlocal mining_minigame_progress, mining_drill_state
        nonlocal mining_minigame_header, mining_minigame_footer
        nonlocal mining_density_header, mining_quality_header, mining_drill_controls
        nonlocal mining_prep_header, mining_prep_description
        nonlocal mining_extraction_succeeded, mining_extraction_text

        crefs = _batch_refs(graph, root, ('_content', 'content'), cache, single_fn=_read_reference_fast)
        content = crefs.get('_content') or crefs.get('content')
        if content is None:
            return

        c_ref_fields: list[str] = []
        if need_speed:
            c_ref_fields.append('speed')
        if need_heat:
            c_ref_fields.extend(('heat', 'heatWarningLabel'))
        if need_vitals:
            c_ref_fields.extend(('hullWarningLabel', 'fsdIndicator', 'shields', 'playerHullIndicator'))
        if need_target_summary:
            c_ref_fields.append('targetPanel')
        if need_target_combat:
            c_ref_fields.extend(('targetShields', 'targetHullIndicator', 'legalPlate'))
        if need_distance:
            c_ref_fields.append('cruisePanel')
        if topic == 'all':
            c_ref_fields.append('locationPanel')
        if need_docking:
            c_ref_fields.extend(('dockingInfo', 'dockingSpeed'))

        content_refs = (
            _batch_refs(graph, content, c_ref_fields, cache, single_fn=_read_reference_fast)
            if c_ref_fields else {}
        )

        if need_speed:
            spd_sub = content_refs.get('speed')
            if spd_sub is not None and spd_sub.get('own_visible') is not False:
                speed_text = _read_text_ref(graph, spd_sub, 'speedText', cache)
                desired = _read_number_field(graph, spd_sub, '_desired', cache)
                if desired is not None and -1.05 <= desired <= 1.05:
                    throttle_desired = round(desired, 4)

        if need_heat:
            heat_sub = content_refs.get('heat')
            if heat_sub is not None:
                raw_heat = _read_text_ref(graph, heat_sub, 'label', cache)
                if raw_heat is None and heat_sub.get('own_visible') is not False:
                    _ht, heat_texts = _collect_subcomponent_texts(graph, content, 'heat', cache, max_nodes=12)
                    raw_heat = next((v for _n, v in heat_texts if '%' in v), None) or (
                        heat_texts[0][1] if heat_texts else None
                    )
                heat_text = _clean_percent_text(raw_heat)
            hw_ref = content_refs.get('heatWarningLabel')
            if hw_ref is not None and hw_ref.get('own_visible') is True:
                hw_txt = _read_text_ref(graph, hw_ref, 'label', cache)
                if hw_txt is None:
                    hw_node = _display_node_for_ref(graph, hw_ref)
                    if hw_node is not None:
                        hw_texts = _collect_named_texts(graph, hw_node, max_nodes=8)
                        hw_txt = next((_clean_hud_text(v) for _n, v in hw_texts if _clean_hud_text(v)), None)
                heat_warning = bool(hw_txt)
            if heat_warning:
                heat_pct = _parse_percent_value(heat_text)
                if heat_pct is not None and heat_pct < 80.0:
                    heat_warning = False

        if need_vitals:
            hull_warn_ref = content_refs.get('hullWarningLabel')
            if hull_warn_ref is not None and hull_warn_ref.get('own_visible') is True:
                hl_txt = _read_text_ref(graph, hull_warn_ref, 'label', cache)
                if hl_txt is None:
                    hl_node = _display_node_for_ref(graph, hull_warn_ref)
                    if hl_node is not None:
                        hl_texts = _collect_named_texts(graph, hl_node, max_nodes=8)
                        hl_txt = next((_clean_hud_text(v) for _n, v in hl_texts if _clean_hud_text(v)), None)
                hull_warning = bool(hl_txt)
            fsd_ind_ref = content_refs.get('fsdIndicator')
            fsd_cooldown_hud = bool(fsd_ind_ref is not None and fsd_ind_ref.get('own_visible') is True)

            sh_sub = content_refs.get('shields')
            if sh_sub is not None and sh_sub.get('own_visible') is not False:
                for sh_fld in ('percentageLabelField', 'rechargingLabelField', 'offLabelField'):
                    val = _read_text_ref(graph, sh_sub, sh_fld, cache)
                    if val:
                        shield_text = _clean_percent_text(val)
                        break
                if shield_text is None:
                    _s, sh_texts = _collect_subcomponent_texts(graph, content, 'shields', cache, max_nodes=24)
                    pct = next((_clean_percent_text(v) for _n, v in sh_texts if '%' in v), None)
                    shield_text = pct or (sh_texts[0][1] if sh_texts else None)

            hull_sub = content_refs.get('playerHullIndicator')
            if hull_sub is not None and hull_sub.get('own_visible') is not False:
                raw_hull = _read_text_ref(graph, hull_sub, '_valueField', cache)
                if raw_hull is None:
                    _h, hull_texts = _collect_subcomponent_texts(
                        graph, content, 'playerHullIndicator', cache, max_nodes=12,
                    )
                    raw_hull = (
                        _pick_first_text(hull_texts, 'valueField')
                        or next((v for _n, v in hull_texts if '%' in v), None)
                    )
                hull_text = _clean_percent_text(raw_hull)
            if hull_warning:
                hull_pct = _parse_percent_value(hull_text)
                if hull_pct is not None and hull_pct > 25.0:
                    hull_warning = False

        if need_target_summary:
            target_panel_name, target_panel_type, target_panel_dist = _read_target_panel_summary(
                graph, content, cache, tgt_sub=content_refs.get('targetPanel'),
            )

        if need_target_combat:
            (
                target_shield_state,
                target_shield_pct,
                target_hull_text,
                target_info_lines,
                target_module_name,
                target_module_health,
                legal_plate_text,
            ) = _read_target_combat_details(graph, content, cache, content_refs=content_refs)

        if need_mining:
            (
                mining_active,
                mining_progress,
                mining_minigame_active,
                mining_minigame_progress,
                mining_drill_state,
                mining_minigame_header,
                mining_minigame_footer,
                mining_density_header,
                mining_quality_header,
                mining_drill_controls,
                mining_prep_header,
                mining_prep_description,
                mining_extraction_succeeded,
                mining_extraction_text,
            ) = _read_target_mining_details(graph, content, cache, tgt_sub=content_refs.get('targetPanel'))

        if need_distance:
            cr_sub = content_refs.get('cruisePanel')
            if cr_sub is not None and cr_sub.get('own_visible') is not False:
                cr_texts = _batch_text_refs(
                    graph, cr_sub, ('locationName', 'distance', 'distanceText', 'speedText', 'alignmentLabel'), cache,
                )
                cruise_name = cr_texts.get('locationName')
                cruise_dist = cr_texts.get('distance') or cr_texts.get('distanceText')
                cruise_speed = cr_texts.get('speedText')
                cruise_align = cr_texts.get('alignmentLabel')

        if topic == 'all':
            loc_sub = content_refs.get('locationPanel')
            if loc_sub is not None and loc_sub.get('own_visible') is not False:
                location_name = _read_text_ref(graph, loc_sub, 'locationName', cache)

        if need_docking:
            di_sub = content_refs.get('dockingInfo')
            if di_sub is not None and di_sub.get('own_visible') is True:
                docking_info_text = (
                    _read_text_ref(graph, di_sub, 'tf', cache)
                    or _read_text_ref(graph, di_sub, 'tfShort', cache)
                )
            ds_sub = content_refs.get('dockingSpeed')
            if ds_sub is not None and ds_sub.get('own_visible') is True:
                raw_ds_txt = _read_text_ref(graph, ds_sub, 'speedText', cache)
                if raw_ds_txt is not None:
                    cleaned_ds = raw_ds_txt.lstrip('&').strip()
                    docking_speed_text = cleaned_ds or raw_ds_txt
                ds_vals = _batch_fields(
                    graph,
                    ds_sub,
                    (('_correctSpeed', 'boolean'), ('_tooFastSpeed', 'boolean'), ('_speed', 'number')),
                    cache,
                    single_fn=_read_field_fast,
                    number_fn=_read_number_field,
                )
                corr_b = ds_vals.get('_correctSpeed')
                fast_b = ds_vals.get('_tooFastSpeed')
                if isinstance(corr_b, bool):
                    docking_speed_correct = corr_b
                if isinstance(fast_b, bool):
                    docking_speed_too_fast = fast_b
                if docking_speed_correct is None and docking_speed_too_fast is None:
                    # Verified in CockpitGaugePanelApp.abc (components::DockingSpeed.setSpeed):
                    # _correctSpeed / _tooFastSpeed are ColorTransform slots, while _speed (Number)
                    # holds the normalized docking speed ratio (> 1.0 => too fast).
                    ds_ratio = ds_vals.get('_speed')
                    if isinstance(ds_ratio, (int, float)) and math.isfinite(ds_ratio):
                        docking_speed_too_fast = float(ds_ratio) > 1.0
                        docking_speed_correct = not docking_speed_too_fast
            if topic == 'docking':
                speed_text = _read_text_ref(graph, content, 'speedText', cache)
                if speed_text is None:
                    swd_sub = _read_reference_fast(graph, content, 'speedWhileDocking', cache)
                    if swd_sub is not None and swd_sub.get('own_visible') is not False:
                        speed_text = _read_text_ref(graph, swd_sub, 'speedText', cache)
                if speed_text is None:
                    spd_sub = _read_reference_fast(graph, content, 'speed', cache)
                    if spd_sub is not None and spd_sub.get('own_visible') is not False:
                        speed_text = _read_text_ref(graph, spd_sub, 'speedText', cache)

    try:
        fast_hit = validate_hud_roots_fast(
            io, session.module_base, cache, 'telemetry',
            read_chain_fn=_read_resource_chain_fast,
            class_name_fn=_cached_class_name,
            packet_cls=DiscoveryPacket,
        )
        if fast_hit is not None and fast_hit['targets']:
            tgt = fast_hit['targets'][0]
            found_gauge = True
            _read_gauge_root(tgt['graph'], tgt['root'])
        else:
            registry = read_ui_scheduler_components(
                io.read, io.module_read, build_id=session.build_id, module_base=session.module_base,
                recheck=False,
            )
            seen: set[int] = set()
            all_settled = True
            scan_clean = True
            try:
                io._button_group_meta = {}
            except Exception:
                pass
            comps = registry['components']
            order = list(range(len(comps)))
            if (cache is not None and cache.gauge_component_index is not None
                    and 0 <= cache.gauge_component_index < len(comps)):
                idx0 = cache.gauge_component_index
                order = [idx0] + [i for i in order if i != idx0]
            for comp_idx in order:
                comp = comps[comp_idx]
                if found_gauge:
                    break
                group = _read_registered_resources_fast(io, session.module_base, comp)
                if not group['settled']:
                    all_settled = False
                    continue
                mgr = number(group['manager'])
                verified_holders = _validate_group_non_target_holders(
                    io, cache, group['resources'], _GAUGE_HUD_APP_CLASSES, seen,
                )
                for row in _sort_gauge_resources(group['resources'], cache):
                    res = number(row['resource'])
                    if res in seen:
                        continue
                    seen.add(res)
                    if cache is not None and verified_holders and res in verified_holders:
                        pre_cls = cache.get_resource_class(res)
                        if pre_cls is not None and pre_cls != 'CockpitGaugePanelApp':
                            continue
                    graph = DiscoveryPacket(io, session.module_base)
                    try:
                        chain = _read_resource_chain_fast(io, session.module_base, res, number(row['node']) + 16, mgr)
                        root_addr = number(chain['root'])
                        holder_addr = number(chain['holder']) if 'holder' in chain else None
                        if cache is not None:
                            prev_root = cache.resource_roots.get(res)
                            prev_holder = cache.resource_holders.get(res)
                            if ((prev_root is not None and prev_root != root_addr)
                                    or (prev_holder is not None and holder_addr is not None and prev_holder != holder_addr)):
                                cache.invalidate_resource(res, clear_traits=True)
                            cached_cls = cache.get_resource_class(res, root_addr, holder_addr=holder_addr)
                            if cached_cls is not None and cached_cls != 'CockpitGaugePanelApp':
                                continue
                        root = graph.from_display(root_addr, number(chain['root_owner_slot']))
                        cls = _cached_class_name(graph, root, cache)
                        if cache is not None:
                            cache.set_resource_class(res, cls, root_addr, holder_addr=holder_addr)
                    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                        raise
                    except Exception:
                        scan_clean = False
                        continue

                    if cls != 'CockpitGaugePanelApp':
                        continue

                    found_gauge = True
                    if cache is not None:
                        cache.gauge_component_index = comp_idx
                        if all_settled and scan_clean:
                            entry = capture_hud_fast_entry(
                                io, session.module_base, registry,
                                [{
                                    'comp_idx': comp_idx, 'res': res, 'node_addr': number(row['node']),
                                    'mgr': mgr, 'expected_root': root_addr, 'expected_holder': holder_addr,
                                    'expected_cls': cls,
                                }],
                                all_settled=all_settled,
                            )
                            if entry is not None:
                                cache.hud_roots_fast['telemetry'] = entry
                    _read_gauge_root(graph, root)
                    break
    except BaseException:
        failed = True
        raise
    finally:
        packet_end = _finish_packet(session, discard_only=failed)

    if (not isinstance(packet_end, dict)
            or packet_end.get('validated') is not True
            or packet_end.get('identity_and_file_verified_at_end') is not True
            or not found_gauge):
        return None

    best_distance = cruise_dist or target_panel_dist
    best_name = cruise_name or target_panel_name or target_panel_type

    return HudTelemetrySnapshot(
        speed_text=speed_text,
        throttle_desired=throttle_desired,
        heat_text=heat_text,
        shield_text=shield_text,
        hull_text=hull_text,
        target_name=best_name,
        target_type=target_panel_type if target_panel_type != best_name else None,
        target_distance=best_distance,
        cruise_name=cruise_name,
        cruise_distance=cruise_dist,
        cruise_speed=cruise_speed,
        cruise_alignment=cruise_align,
        location_name=location_name,
        heat_warning=heat_warning,
        hull_warning=hull_warning,
        fsd_cooldown_hud=fsd_cooldown_hud,
        docking_info_text=docking_info_text,
        docking_speed_text=docking_speed_text,
        docking_speed_correct=docking_speed_correct,
        docking_speed_too_fast=docking_speed_too_fast,
        target_shield_state=target_shield_state,
        target_shield_pct=target_shield_pct,
        target_hull_text=target_hull_text,
        target_info_lines=target_info_lines,
        target_module_name=target_module_name,
        target_module_health=target_module_health,
        legal_plate_text=legal_plate_text,
        mining_active=mining_active,
        mining_progress=mining_progress,
        mining_minigame_active=mining_minigame_active,
        mining_minigame_progress=mining_minigame_progress,
        mining_drill_state=mining_drill_state,
        mining_minigame_header=mining_minigame_header,
        mining_minigame_footer=mining_minigame_footer,
        mining_density_header=mining_density_header,
        mining_quality_header=mining_quality_header,
        mining_drill_controls=mining_drill_controls,
        mining_prep_header=mining_prep_header,
        mining_prep_description=mining_prep_description,
        mining_extraction_succeeded=mining_extraction_succeeded,
        mining_extraction_text=mining_extraction_text,
        validated=True,
        elapsed_ms=packet_end.get('elapsed_ms', 0),
        request_count=io.count,
    )


def _read_target_panel_summary(
    graph: DiscoveryPacket,
    content: dict,
    cache: UISessionCache | None,
    *,
    tgt_sub: Any = _UNSET,
) -> tuple[str | None, str | None, str | None]:
    """Read (target_name, target_type, target_distance) from CockpitGaugePanelApp._content.targetPanel."""
    if tgt_sub is _UNSET:
        tgt_sub = _read_reference_fast(graph, content, 'targetPanel', cache)
    if tgt_sub is None or tgt_sub.get('own_visible') is False:
        return None, None, None
    dist = _read_text_ref(graph, tgt_sub, 'distance', cache)
    ship_nm = _read_text_ref(graph, tgt_sub, 'shipName', cache)
    type_nm = _read_text_ref(graph, tgt_sub, 'typeName', cache)
    mat_name: str | None = None
    mat_sub = _read_reference_fast(graph, tgt_sub, 'infoContainerMaterial', cache)
    if mat_sub is not None and mat_sub.get('own_visible') is not False:
        mat_name = _read_text_ref(graph, mat_sub, 'itemHeaderText', cache)
        if mat_name is None and mat_sub.get('display') in graph.nodes:
            mat_node = _display_node_with_name(graph, mat_sub['display'], path=[])
            for fname, raw in _collect_named_texts(graph, mat_node, max_nodes=16):
                if fname == 'itemHeaderText':
                    cleaned = _clean_text_token(raw)
                    if cleaned:
                        mat_name = cleaned
                        break
    if mat_name:
        return mat_name, (ship_nm or type_nm), dist
    info_line = _read_first_line_text_ref(graph, tgt_sub, 'info', cache)
    return (info_line or ship_nm or type_nm), (ship_nm or type_nm), dist
