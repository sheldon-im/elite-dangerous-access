"""O(1) Scaleform core.focus::FocusManager static lookup and fast ancestor resolution."""
from __future__ import annotations

import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.hubs.scaleform.constants import DISPLAY_AS3_VTABLES as _DISPLAY_AS3_VTABLES, VT
from native.collector.packet_session import number
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform.focus_extract import _extract_focused_node_hit
from native.hubs.scaleform.focus_format import _resolve_section_or_popup
from native.hubs.scaleform.focus_popups import (
    _LINEAR_FOCUS_HANDLER_FIELDS,
    _check_hud_popup_focus,
    _detect_linear_focus_handler_field,
)
from native.hubs.scaleform.focus_walk import _walk_focus_tree
from native.hubs.scaleform.labels import (
    ROOT_PRIORITY,
    _is_interactive_control_class,
    _is_list_container_class,
    _short_class_name,
)
from native.hubs.scaleform.memory import (
    _cached_class_name,
    _display_node_with_name,
    _io_read_many,
    _read_fields_fast,
    _resolve_slot_offset,
)
from native.hubs.scaleform.models import UIReadAborted, UISessionCache
from native.hubs.scaleform.root_managers import (
    build_root_gate_read_keys as _build_root_gate_read_keys,
    parse_root_gate_reads as _parse_root_gate_reads,
    resolve_focus_manager_for_root as _ORIG_RESOLVE_FM,
    resolve_root_managers_for_root as _resolve_root_managers_for_root,
)
_resolve_focus_manager_for_root = _ORIG_RESOLVE_FM
from native.hubs.scaleform.screens._batch import _batch_menu_strings
from native.hubs.scaleform.screens.fire_groups import check_fire_group_row_focus
from native.hubs.scaleform.screens.text_input import _is_text_input_control
from native.hubs.scaleform.screens.widgets import _is_outer_layout_wrapper



_NO_FOCUS_MANAGER = object()


def _resolve_ancestors_fast(
    graph: DiscoveryPacket,
    foc_node: dict,
    *,
    root_display: int,
    holder: int,
    root_class: str | None,
    cache: UISessionCache,
) -> tuple[tuple[tuple[dict, str | None], ...], str | None, str | None, str | None, int | None] | None:
    """Resolve and verify ancestor chain from foc_node.parent up to root_display.

    Uses a per-(holder, parent_display) cache re-verified in ONE read_batch so
    sibling navigation skips 20+ sequential display-parent hops while remaining fail-closed.
    """
    io = graph.io
    module_base = graph.base
    parent_addr = foc_node.get('parent') or 0
    if foc_node['address'] == root_display:
        return (), None, None, None, None
    if not parent_addr or (parent_addr & 7):
        return None

    first_owner_slot = foc_node['address'] + 0x38
    cache_key = (holder, parent_addr)
    cached = cache.ancestor_chains.get(cache_key)
    if cached is not None and cached.get('root_display') == root_display:
        entries = cached['entries']  # bottom-up: parent_addr .. root_display
        batch_keys: list[tuple[int, int, int, int, int]] = []
        fi_positions: list[tuple[int, int]] = []  # (entry_idx, batch_raw_idx)
        for idx, ent in enumerate(entries):
            addr = ent['address']
            slot = first_owner_slot if idx == 0 else (entries[idx - 1]['address'] + 0x38)
            batch_keys.append((addr, 0x70, slot, addr, 0xe8))
            fi_off = ent['focused_index_off']
            if fi_off is not None and ent['as3'] and ent['as3_slot']:
                batch_keys.append((ent['as3_slot'], 8, slot, addr, 0x500))
                fi_positions.append((idx, len(batch_keys)))
                batch_keys.append((ent['as3'] + fi_off, 4, ent['as3_slot'], ent['as3'], fi_off + 4))
        try:
            raws = _io_read_many(io, tuple(batch_keys))
        except UIReadAborted:
            raise
        except (PacketAnchorChanged, NativeReadError):
            cache.ancestor_chains.pop(cache_key, None)
            raise
        except Exception:
            cache.ancestor_chains.pop(cache_key, None)
            raws = None
        if raws is not None:
            valid = True
            cursor = 0
            live_fi: dict[int, int] = {}
            built_bottom_up: list[tuple[dict, str | None]] = []
            for idx, ent in enumerate(entries):
                addr = ent['address']
                slot = first_owner_slot if idx == 0 else (entries[idx - 1]['address'] + 0x38)
                hdr = raws[cursor]
                cursor += 1
                vt_rva = struct.unpack_from('<Q', hdr, 0)[0] - module_base
                par = struct.unpack_from('<Q', hdr, 0x38)[0]
                flags = hdr[0x6a:0x6e]
                own_vis = bool(int.from_bytes(flags[:2], 'little') & 0x4000)
                b_idx = flags[3]
                if (vt_rva != ent['vtable_rva']
                        or par != ent['parent']
                        or not own_vis
                        or b_idx != ent['bridge_index']):
                    valid = False
                    break
                fi_off = ent['focused_index_off']
                if fi_off is not None and ent['as3'] and ent['as3_slot']:
                    as3_raw = raws[cursor]
                    fi_raw = raws[cursor + 1]
                    cursor += 2
                    if struct.unpack('<Q', as3_raw)[0] != ent['as3']:
                        valid = False
                        break
                    fi_val = struct.unpack('<i', fi_raw)[0]
                    if fi_val >= 0:
                        live_fi[idx] = fi_val
                node_dict = {
                    'address': addr,
                    'owner_slot': slot,
                    'vtable_rva': vt_rva,
                    'parent': par,
                    'own_visible': True,
                    'bridge_index': b_idx,
                    'kind': 'container',
                    'name': ent['name'],
                    'path': [],
                }
                if addr not in graph.nodes:
                    graph.nodes[addr] = dict(node_dict)
                built_bottom_up.append((node_dict, ent['cls']))
            if valid:
                ancestors = tuple(reversed(built_bottom_up))
                sec_name: str | None = None
                sec_label: str | None = None
                pop_label: str | None = None
                for anc_node, anc_cls in ancestors:
                    new_sec, new_pop = _resolve_section_or_popup(
                        anc_node.get('name'), anc_cls, root_class=root_class,
                    )
                    if new_sec is not None:
                        sec_name = anc_node.get('name') or _short_class_name(anc_cls)
                        sec_label = new_sec
                    if new_pop is not None:
                        pop_label = new_pop
                f_idx: int | None = None
                for idx in range(len(entries) - 1, -1, -1):
                    if idx in live_fi:
                        f_idx = live_fi[idx]
                return ancestors, sec_name, sec_label, pop_label, f_idx
            cache.ancestor_chains.pop(cache_key, None)

    # Cold walk from foc_node.parent up to root_display (1 repeating chase or 1 read per hop, then batched metadata).
    raw_chain: list[dict[str, Any]] = []
    seen: set[int] = {foc_node['address']}
    cur = parent_addr
    slot = first_owner_slot
    expected_vt = module_base + VT['container']
    reached_root = False
    session = getattr(io, 'session', None) or io
    root_node = graph.nodes.get(root_display)
    stage_addr = root_node.get('parent') if isinstance(root_node, dict) else None
    has_stage_stop = type(stage_addr) is int and stage_addr > 0
    if (
        getattr(session, 'supports_chase', False) is True
        and callable(getattr(session, 'chase', None))
        and (has_stage_stop or getattr(session, '_packet_fast_mode', False) is True)
    ):
        chase_spec = {
            'start_kind': 'heap',
            'start_addr': parent_addr,
            'owner_slot': first_owner_slot,
            'expected_owner': parent_addr,
            'span': 0xe8,
            'max_hops': 32,
            'stop_addr': stage_addr if has_stage_stop else 0,
            'repeat': True,
            'soft': not has_stage_stop,
            'steps': (
                {
                    'next_off': 0x38,
                    'span': 0xe8,
                    'expected_vtable_rva': VT['container'],
                    'captures': ((0, 0x78),),
                },
            ),
        }
        try:
            call_fn = getattr(io, 'call', None)
            ch_res = (
                call_fn('chase', [32], lambda: session.chase(chase_spec))
                if callable(call_fn)
                else session.chase(chase_spec)
            )
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return None
        for hop in ch_res.get('hops') or ():
            addr = number(hop['addr'])
            if not addr or (addr & 7) or addr in seen:
                return None
            seen.add(addr)
            caps = hop.get('captures') or ()
            if not caps or len(caps[0]) < 0x78:
                return None
            hdr = caps[0]
            if struct.unpack_from('<Q', hdr, 0)[0] != expected_vt:
                return None
            par = struct.unpack_from('<Q', hdr, 0x38)[0]
            flags = hdr[0x6a:0x6e]
            own_vis = bool(int.from_bytes(flags[:2], 'little') & 0x4000)
            if not own_vis:
                return None
            b_idx = flags[3]
            extra = struct.unpack_from('<Q', hdr, 0x70)[0]
            raw_chain.append({
                'address': addr,
                'owner_slot': number(hop['owner_slot']),
                'vtable_rva': VT['container'],
                'parent': par,
                'bridge_index': b_idx,
                'extra': extra,
                'name': None,
                'cls': None,
                'as3': 0,
                'as3_slot': 0,
                'focused_index_off': None,
                'focused_index': None,
            })
            if addr == root_display:
                reached_root = True
                break
        if not reached_root:
            return None
    else:
        while cur and len(raw_chain) < 32:
            if (cur & 7) or cur in seen:
                return None
            seen.add(cur)
            try:
                hdr = io.read(cur, 0x78, slot, cur, 0xe8)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                return None
            vt = struct.unpack_from('<Q', hdr, 0)[0]
            if vt != expected_vt:
                return None
            par = struct.unpack_from('<Q', hdr, 0x38)[0]
            flags = hdr[0x6a:0x6e]
            own_vis = bool(int.from_bytes(flags[:2], 'little') & 0x4000)
            if not own_vis:
                return None
            b_idx = flags[3]
            extra = struct.unpack_from('<Q', hdr, 0x70)[0]
            raw_chain.append({
                'address': cur,
                'owner_slot': slot,
                'vtable_rva': VT['container'],
                'parent': par,
                'bridge_index': b_idx,
                'extra': extra,
                'name': None,
                'cls': None,
                'as3': 0,
                'as3_slot': 0,
                'focused_index_off': None,
                'focused_index': None,
            })
            if cur == root_display:
                reached_root = True
                break
            slot = cur + 0x38
            cur = par
        if not reached_root:
            return None

    # Batch-read non-null extra->name_node pointers for all ancestors.
    extra_idxs = [i for i, e in enumerate(raw_chain) if e['extra'] and not (e['extra'] & 7)]
    if extra_idxs:
        try:
            nn_raws = _io_read_many(io, tuple(
                (raw_chain[i]['extra'] + 0x10, 8, raw_chain[i]['address'] + 0x70, raw_chain[i]['extra'], 0x18)
                for i in extra_idxs
            ))
            menu = getattr(graph, 'menu', None)
            if menu is not None and hasattr(menu, 'string'):
                str_targets: list[tuple[int, int, int]] = []
                for i, nn_raw in zip(extra_idxs, nn_raws):
                    nn = struct.unpack('<Q', nn_raw)[0]
                    if nn and not (nn & 7):
                        str_targets.append((i, nn, raw_chain[i]['extra'] + 0x10))
                if str_targets:
                    names = _batch_menu_strings(io, menu, [(nn, slot) for _i, nn, slot in str_targets])
                    for (i, _nn, _slot), s_val in zip(str_targets, names):
                        raw_chain[i]['name'] = s_val
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            pass

    # Batch-read AS3 bridges for all ancestors with bridge_index > 0.
    br_idxs = [i for i, e in enumerate(raw_chain) if e['bridge_index'] > 0]
    if br_idxs:
        try:
            br_raws = _io_read_many(io, tuple(
                (raw_chain[i]['address'] + raw_chain[i]['bridge_index'] * 4, 32,
                 raw_chain[i]['owner_slot'], raw_chain[i]['address'], 0x500)
                for i in br_idxs
            ))
            as3_idxs: list[int] = []
            for i, braw in zip(br_idxs, br_raws):
                addr = raw_chain[i]['address']
                iface = addr + raw_chain[i]['bridge_index'] * 4
                s16 = struct.unpack_from('<Q', braw, 16)[0]
                s8 = struct.unpack_from('<Q', braw, 8)[0]
                s_ptr = s16 or s8
                s_slot = iface + (16 if s16 else 8)
                if (struct.unpack_from('<Q', braw, 0)[0] == module_base + VT['movieclip_bridge']
                        and struct.unpack_from('<Q', braw, 24)[0] == addr
                        and s_ptr and not (s_ptr & 7)):
                    raw_chain[i]['as3'] = s_ptr
                    raw_chain[i]['as3_slot'] = s_slot
                    as3_idxs.append(i)
            if as3_idxs:
                as3_raws = _io_read_many(io, tuple(
                    (raw_chain[i]['as3'], 0x90, raw_chain[i]['as3_slot'], raw_chain[i]['as3'], 0x90)
                    for i in as3_idxs
                ))
                fi_to_read: list[tuple[int, int]] = []
                for i, araw in zip(as3_idxs, as3_raws):
                    avt = struct.unpack_from('<Q', araw, 0)[0] - module_base
                    tr = struct.unpack_from('<Q', araw, 0x28)[0]
                    disp = struct.unpack_from('<Q', araw, 0x88)[0]
                    if avt not in _DISPLAY_AS3_VTABLES or not tr or (tr & 7) or disp != raw_chain[i]['address']:
                        raw_chain[i]['as3'] = 0
                        raw_chain[i]['as3_slot'] = 0
                        continue
                    item = {
                        'as3': raw_chain[i]['as3'],
                        'owner_slot': raw_chain[i]['as3_slot'],
                        'traits': tr,
                        'display': disp,
                        'instance_vtable_rva': avt,
                        'own_visible': True,
                    }
                    graph.instances[item['as3']] = item
                    try:
                        raw_chain[i]['cls'] = _cached_class_name(graph, item, cache)
                    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                        raise
                    except Exception:
                        raw_chain[i]['cls'] = None
                    try:
                        fi_off = _resolve_slot_offset(graph, item, '_focusedIndex', 'int32', cache)
                    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                        raise
                    except Exception:
                        fi_off = None
                    if fi_off is not None:
                        raw_chain[i]['focused_index_off'] = fi_off
                        fi_to_read.append((i, fi_off))
                if fi_to_read:
                    fi_raws = _io_read_many(io, tuple(
                        (raw_chain[i]['as3'] + off, 4, raw_chain[i]['as3_slot'], raw_chain[i]['as3'], off + 4)
                        for i, off in fi_to_read
                    ))
                    for (i, _off), fraw in zip(fi_to_read, fi_raws):
                        val = struct.unpack('<i', fraw)[0]
                        if val >= 0:
                            raw_chain[i]['focused_index'] = val
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            pass

    # Compute top-down section/popup/focused_index matching _walk_focus_tree rules.
    section_name: str | None = None
    section_label: str | None = None
    popup_label: str | None = None
    focused_index: int | None = None
    built_top_down: list[tuple[dict, str | None]] = []
    for ent in reversed(raw_chain):
        node_dict = {
            'address': ent['address'],
            'owner_slot': ent['owner_slot'],
            'vtable_rva': ent['vtable_rva'],
            'parent': ent['parent'],
            'own_visible': True,
            'bridge_index': ent['bridge_index'],
            'kind': 'container',
            'name': ent['name'],
            'path': [],
        }
        if ent['address'] not in graph.nodes:
            graph.nodes[ent['address']] = dict(node_dict)
        new_sec, new_pop = _resolve_section_or_popup(ent['name'], ent['cls'], root_class=root_class)
        if new_sec is not None:
            section_name = ent['name'] or _short_class_name(ent['cls'])
            section_label = new_sec
        if new_pop is not None:
            popup_label = new_pop
        if ent['focused_index'] is not None:
            focused_index = ent['focused_index']
        built_top_down.append((node_dict, ent['cls']))

    if len(cache.ancestor_chains) >= 64:
        cache.ancestor_chains.pop(next(iter(cache.ancestor_chains)), None)
    cache.ancestor_chains[cache_key] = {
        'root_display': root_display,
        'section_name': section_name,
        'section_label': section_label,
        'popup_label': popup_label,
        'entries': tuple(
            {
                'address': e['address'],
                'vtable_rva': e['vtable_rva'],
                'parent': e['parent'],
                'bridge_index': e['bridge_index'],
                'name': e['name'],
                'cls': e['cls'],
                'as3': e['as3'],
                'as3_slot': e['as3_slot'],
                'focused_index_off': e['focused_index_off'],
            }
            for e in raw_chain
        ),
    }
    return tuple(built_top_down), section_name, section_label, popup_label, focused_index


def _read_focus_via_focus_manager(
    graph: DiscoveryPacket,
    *,
    chain: dict[str, Any],
    root: dict,
    root_class: str,
    cache: UISessionCache | None,
    section_seen: list[tuple[dict, str, str]] | None = None,
    hud_popup_seen: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """O(1) focused-control lookup via core.focus::FocusManager.instance._currentFocus.

    Returns a focus hit dict on verified match, or None to trigger fail-closed tree-walk fallback.
    """
    io = getattr(graph, 'io', None)
    try:
        io._focus_manager_verified_null = False
    except Exception:
        pass
    if (cache is None
            or io is None
            or not callable(getattr(io, 'read_many', None))
            or getattr(getattr(io, 'session', None), 'supports_read_batch', False) is not True
            or 'holder' not in chain):
        return None
    holder = number(chain['holder'])
    root_display = number(chain['root'])

    fm = cache.focus_managers.get(holder, _NO_FOCUS_MANAGER)
    root_mgrs = cache.root_managers.get(holder) if hasattr(cache, 'root_managers') else None
    if fm is _NO_FOCUS_MANAGER or not isinstance(fm, dict) or fm.get('root_display') not in (None, root_display):
        if _resolve_focus_manager_for_root is not _ORIG_RESOLVE_FM:
            fm_only = _resolve_focus_manager_for_root(io, graph.base, root, root_display=root_display)
            bundle = (
                {'root_display': root_display, 'focus_manager': fm_only,
                 'invalidation_manager': None, 'popup_manager': None}
                if fm_only is not None else None
            )
        else:
            bundle = _resolve_root_managers_for_root(io, graph.base, root, root_display=root_display)
        if bundle is not None:
            fm = bundle.get('focus_manager')
            if isinstance(fm, dict):
                if fm.get('root_display') is None:
                    fm['root_display'] = root_display
                cache.focus_managers[holder] = fm
            else:
                cache.focus_managers.pop(holder, None)
            if hasattr(cache, 'root_managers'):
                cache.root_managers[holder] = bundle
            root_mgrs = bundle
        else:
            cache.focus_managers.pop(holder, None)
            if hasattr(cache, 'root_managers'):
                cache.root_managers.pop(holder, None)
            fm = None
            root_mgrs = None
    if fm is None or fm.get('absent') is True:
        return None

    inv_meta = root_mgrs.get('invalidation_manager') if isinstance(root_mgrs, dict) else None
    gate_state = {'focus_locked': False, 'focus_locked_above': None, 'root_settled': None}
    try:
        fm_inst_slot = fm['fm_cls'] + fm['inst_offset']
        cached_fm_inst = fm.get('fm_inst')
        fm_inst: int | None = None
        it_raw: bytes | None = None
        cf_raw: bytes | None = None
        if type(cached_fm_inst) is int and cached_fm_inst > 0 and not (cached_fm_inst & 7):
            try:
                gate_keys, gate_pos = _build_root_gate_read_keys(fm, cached_fm_inst, fm_inst_slot, inv_meta)
                read_keys = (
                    (fm_inst_slot, 8, fm['fm_cls_slot'], fm['fm_cls'], 4096),
                    (cached_fm_inst + 0x28, 8, fm_inst_slot, cached_fm_inst, 4096),
                    (cached_fm_inst + fm['cf_offset'], 8, fm_inst_slot, cached_fm_inst, 4096),
                ) + tuple(gate_keys)
                all_raws = _io_read_many(io, read_keys)
                inst_raw, it_raw, cf_raw = all_raws[0], all_raws[1], all_raws[2]
                live_fm_inst = struct.unpack('<Q', inst_raw)[0]
                if live_fm_inst != cached_fm_inst:
                    fm.pop('fm_inst', None)
                    it_raw = cf_raw = None
                    if not live_fm_inst or (live_fm_inst & 7):
                        return None
                    fm_inst = live_fm_inst
                else:
                    fm_inst = cached_fm_inst
                    if gate_keys:
                        gate_state = _parse_root_gate_reads(all_raws[3:], gate_pos, inv_meta)
            except (UIReadAborted, PacketAnchorChanged):
                raise
            except NativeReadError:
                fm.pop('fm_inst', None)
                fm_inst = None
                it_raw = cf_raw = None
                inv_meta = None
                if isinstance(root_mgrs, dict):
                    root_mgrs['invalidation_manager'] = None
        if fm_inst is None:
            fm_inst_raw = io.read(
                fm_inst_slot, 8, fm['fm_cls_slot'], fm['fm_cls'], 4096,
            )
            fm_inst = struct.unpack('<Q', fm_inst_raw)[0]
            if not fm_inst or (fm_inst & 7):
                return None
        if it_raw is None or cf_raw is None:
            gate_keys, gate_pos = _build_root_gate_read_keys(fm, fm_inst, fm_inst_slot, inv_meta)
            read_keys = (
                (fm_inst + 0x28, 8, fm_inst_slot, fm_inst, 4096),
                (fm_inst + fm['cf_offset'], 8, fm_inst_slot, fm_inst, 4096),
            ) + tuple(gate_keys)
            all_raws = _io_read_many(io, read_keys)
            it_raw, cf_raw = all_raws[0], all_raws[1]
            if gate_keys:
                gate_state = _parse_root_gate_reads(all_raws[2:], gate_pos, inv_meta)
            fm['fm_inst'] = fm_inst
            fm['fm_inst_slot'] = fm_inst_slot
        if struct.unpack('<Q', it_raw)[0] != fm['fm_it']:
            cache.focus_managers.pop(holder, None)
            if hasattr(cache, 'root_managers'):
                cache.root_managers.pop(holder, None)
            return None
        cur_focus = struct.unpack('<Q', cf_raw)[0]
        if cur_focus == 0:
            try:
                io._focus_manager_verified_null = True
            except Exception:
                pass
            return None
        if cur_focus & 7:
            return None
        foc_obj = graph.instance(cur_focus, fm_inst + fm['cf_offset'])
        if foc_obj.get('own_visible') is False:
            return None
        foc_disp = foc_obj['display']
        if foc_disp not in graph.nodes:
            return None
        foc_node = _display_node_with_name(graph, foc_disp, path=[])
        if foc_node.get('kind') != 'container':
            return None
        foc_cls = _cached_class_name(graph, foc_obj, cache)
    except UIReadAborted:
        raise
    except (PacketAnchorChanged, NativeReadError):
        cache.focus_managers.pop(holder, None)
        if hasattr(cache, 'root_managers'):
            cache.root_managers.pop(holder, None)
        raise
    except Exception:
        return None

    anc_res = _resolve_ancestors_fast(
        graph, foc_node, root_display=root_display, holder=holder,
        root_class=root_class, cache=cache,
    )
    if anc_res is None:
        return None
    ancestors, section_name, section_label, popup_label, focused_index = anc_res
    if section_seen is not None and section_name and section_label:
        for anc_node, anc_cls in ancestors:
            s_lbl, _ = _resolve_section_or_popup(anc_node.get('name'), anc_cls, root_class=root_class)
            if s_lbl is not None:
                section_seen.append((anc_node, anc_node.get('name') or _short_class_name(anc_cls), s_lbl))

    # Apply section/popup/focusedIndex metadata from foc_node itself.
    fvals = _read_fields_fast(
        graph, foc_obj,
        (('_isFocused', 'boolean'), ('_focused', 'boolean'),
         ('_isCurrentFocus', 'boolean'),
         ('_infocus', 'boolean'), ('_inFocus', 'boolean'), ('_editing', 'boolean'),
         ('_isChildFocused', 'boolean'), ('_focusedIndex', 'int32')),
        cache,
    )
    f_self = fvals['_isFocused']
    if f_self is None:
        f_self = fvals['_focused']
    if f_self is None:
        f_self = fvals['_isCurrentFocus']
    if f_self is None:
        f_self = fvals['_infocus']
    if f_self is None:
        f_self = fvals['_inFocus']
    if f_self is not True and fvals['_editing'] is True:
        f_self = True
    if f_self is None and _is_text_input_control(graph, foc_node, foc_obj, foc_cls, cache):
        f_self = True
    f_child = fvals['_isChildFocused']
    if type(fvals['_focusedIndex']) is int and fvals['_focusedIndex'] >= 0:
        focused_index = fvals['_focusedIndex']

    new_sec, new_pop = _resolve_section_or_popup(foc_node.get('name'), foc_cls, root_class=root_class)
    if new_sec is not None:
        section_name = foc_node.get('name') or _short_class_name(foc_cls)
        section_label = new_sec
        if section_seen is not None:
            section_seen.append((foc_node, section_name, section_label))
    if new_pop is not None:
        popup_label = new_pop

    def _attach_gate(res_hit: dict[str, Any] | None) -> dict[str, Any] | None:
        if isinstance(res_hit, dict):
            res_hit['focus_locked'] = bool(res_hit.get('focus_locked')) or bool(gate_state['focus_locked'])
            if res_hit.get('focus_locked_above') is None:
                res_hit['focus_locked_above'] = gate_state['focus_locked_above']
            if res_hit.get('root_settled') is None:
                res_hit['root_settled'] = gate_state['root_settled']
        return res_hit

    short_cls = _short_class_name(foc_cls)
    lh_field, lh_known = _detect_linear_focus_handler_field(graph, foc_obj, short_cls, cache)
    if lh_field is not None and (lh_known or f_self is not True):
        hp_hit = _check_hud_popup_focus(
            graph, foc_node, foc_obj, cache=cache,
            section_name=section_name, section_label=section_label, popup_label=popup_label,
            handler_field=lh_field,
            short_cls=short_cls, root_class=root_class,
            ancestors=ancestors, focused_index=focused_index,
            hud_popup_seen=(hud_popup_seen if lh_known else None),
            focus_locked=gate_state['focus_locked'],
            focus_locked_above=gate_state['focus_locked_above'],
            allow_fallback=lh_known,
        )
        if hp_hit is not None:
            return _attach_gate(hp_hit)
        if short_cls == 'HUDPopup':
            if hud_popup_seen:
                fb_hit = hud_popup_seen[-1].get('fallback_hit')
                if fb_hit is not None:
                    return _attach_gate(fb_hit)
            return None
    if short_cls == 'FireGroupRow':
        return _attach_gate(check_fire_group_row_focus(
            graph, foc_node, cache=cache, ancestors=ancestors,
            section_name=section_name, section_label=section_label,
            popup_label=popup_label, focused_index=focused_index,
        ))
    fg_row = next(
        ((idx, a_node) for idx in range(len(ancestors) - 1, -1, -1)
         for a_node, a_cls in (ancestors[idx],)
         if _short_class_name(a_cls) == 'FireGroupRow'),
        None,
    )
    if fg_row is not None:
        fg_idx, fg_node = fg_row
        return _attach_gate(check_fire_group_row_focus(
            graph, fg_node, cache=cache, ancestors=ancestors[:fg_idx],
            section_name=section_name, section_label=section_label,
            popup_label=popup_label, focused_index=focused_index,
        ))
    if short_cls == 'FireGroupSelector':
        return None

    is_list_container = _is_list_container_class(short_cls)
    if is_list_container:
        walk_hit = _walk_focus_tree(
            graph, foc_node, cache=cache, root_class=root_class,
            in_focus_scope=True,
            section_name=section_name, section_label=section_label,
            popup_label=popup_label, focused_index=focused_index,
            ancestors=ancestors, section_seen=section_seen,
            hud_popup_seen=hud_popup_seen,
            focus_locked=gate_state['focus_locked'],
            focus_locked_above=gate_state['focus_locked_above'],
        )
        if walk_hit is not None:
            return _attach_gate(walk_hit)

    if f_self is True:
        hit = _extract_focused_node_hit(
            graph, foc_node, foc_obj, foc_cls,
            cache=cache, root_class=root_class,
            section_name=section_name, section_label=section_label,
            popup_label=popup_label, focused_index=focused_index,
            ancestors=ancestors,
            start_node=(ancestors[0][0] if (root_class == 'MapUIApp' and ancestors) else None),
            focus_locked=gate_state['focus_locked'],
            focus_locked_above=gate_state['focus_locked_above'],
        )
        if hit is not None:
            return _attach_gate(hit)

    if (not is_list_container) and (f_child is True or short_cls in (
        'PopUp', 'ModuleManagementPopup', 'RefineryBinsPanel',
    )):
        walk_hit = _walk_focus_tree(
            graph, foc_node, cache=cache, root_class=root_class,
            in_focus_scope=True,
            section_name=section_name, section_label=section_label,
            popup_label=popup_label, focused_index=focused_index,
            ancestors=ancestors, section_seen=section_seen,
            hud_popup_seen=hud_popup_seen,
            focus_locked=gate_state['focus_locked'],
            focus_locked_above=gate_state['focus_locked_above'],
        )
        if walk_hit is not None:
            return _attach_gate(walk_hit)
    # Fail-closed fallback for unregistered generic_ui roots only: FocusManager._currentFocus is
    # Scaleform's authoritative focus target. Registered screens rely on verified _walk_focus_tree
    # / parent-delegated handlers when FocusManager lands on a slotless child (f_self is None).
    has_parent_focus_handler = any(
        _short_class_name(a_cls) in _LINEAR_FOCUS_HANDLER_FIELDS
        for _a, a_cls in ancestors
    )
    if (f_self is None
            and (not root_class or root_class not in ROOT_PRIORITY)
            and not has_parent_focus_handler
            and not _is_outer_layout_wrapper(foc_cls)
            and _is_interactive_control_class(short_cls)):
        hit = _extract_focused_node_hit(
            graph, foc_node, foc_obj, foc_cls,
            cache=cache, root_class=root_class,
            section_name=section_name, section_label=section_label,
            popup_label=popup_label, focused_index=focused_index,
            ancestors=ancestors,
            start_node=(ancestors[0][0] if (root_class == 'MapUIApp' and ancestors) else None),
            focus_locked=gate_state['focus_locked'],
            focus_locked_above=gate_state['focus_locked_above'],
        )
        if hit is not None:
            return _attach_gate(hit)
    return None
