"""O(1) Scaleform core.focus::FocusManager static lookup and fast ancestor resolution."""
from __future__ import annotations

import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.as3_catalog import (
    catalog_slots as _catalog_slots,
    qualified_class_name as _qualified_class_name,
)
from native.current_menu_probe import BUILD_ID, VT, number
from native.focus_manager_domain import VT as _FM_DOMAIN_VT
from native.focus_manager_static import (
    VT_CLASS as _FM_VT_CLASS,
    VT_GLOBAL as _FM_VT_GLOBAL,
    VT_GLOBAL_TRAITS as _FM_VT_GLOBAL_TRAITS,
)
from native.menu_discovery import DiscoveryPacket
from native.menu_watch_probe import PacketAnchorChanged
from native.scaleform.focus_extract import _extract_focused_node_hit
from native.scaleform.focus_format import _resolve_section_or_popup
from native.scaleform.focus_popups import (
    _LINEAR_FOCUS_HANDLER_FIELDS,
    _check_fire_group_row_focus,
    _check_hud_popup_focus,
)
from native.scaleform.focus_walk import _walk_focus_tree
from native.scaleform.labels import _short_class_name
from native.scaleform.memory import (
    _cached_class_name,
    _display_node_with_name,
    _io_read_many,
    _read_field_fast,
    _read_fields_fast,
    _resolve_slot_offset,
)
from native.scaleform.models import UIReadAborted, UISessionCache
from native.scaleform.resources import _scaleform_hash24
from native.scaleform.screens._batch import _batch_menu_strings
from native.scaleform.screens.text_input import _is_text_input_control


_FOCUS_MANAGER_DOMAIN_HASH = _scaleform_hash24(b'FocusManager') ^ (_scaleform_hash24(b'core.focus') << 2)
_DISPLAY_AS3_VTABLES = (0x04ec3fe0, 0x04ec3e78)
_NO_FOCUS_MANAGER = object()


def _resolve_focus_manager_for_root(
    io,
    module_base: int,
    root: dict,
    *,
    root_display: int | None = None,
) -> dict[str, Any] | None:
    """Resolve core.focus::FocusManager static class and _currentFocus slot once per SWF holder.

    Returns a metadata dict when resolved, {'absent': True, 'root_display': ...} when domain
    lookup genuinely confirms FocusManager is absent, or None on transient/unverified failures.
    """
    if root_display is None:
        root_display = root.get('display')
    traits = root['traits']
    traits_slot = root['as3'] + 0x28
    try:
        global_obj = struct.unpack('<Q', io.read(traits + 0xe8, 8, traits_slot, traits, 0xf0))[0]
        if not global_obj or (global_obj & 7):
            return None
        g_vt_raw, gt_raw = _io_read_many(io, (
            (global_obj, 8, traits + 0xe8, global_obj, 0x30),
            (global_obj + 0x28, 8, traits + 0xe8, global_obj, 0x30),
        ))
        g_vt, gt = struct.unpack('<Q', g_vt_raw)[0], struct.unpack('<Q', gt_raw)[0]
        if g_vt != module_base + _FM_VT_GLOBAL or not gt or (gt & 7):
            return None
        gt_vt_raw, abc_raw = _io_read_many(io, (
            (gt, 8, global_obj + 0x28, gt, 0x108),
            (gt + 0x100, 8, global_obj + 0x28, gt, 0x108),
        ))
        if struct.unpack('<Q', gt_vt_raw)[0] != module_base + _FM_VT_GLOBAL_TRAITS:
            return None
        abc_file = struct.unpack('<Q', abc_raw)[0]
        if not abc_file or (abc_file & 7):
            return None
        file_vt_raw, domain_raw = _io_read_many(io, (
            (abc_file, 8, gt + 0x100, abc_file, 0x148),
            (abc_file + 0x30, 8, gt + 0x100, abc_file, 0x148),
        ))
        if struct.unpack('<Q', file_vt_raw)[0] != module_base + _FM_DOMAIN_VT['file']:
            return None
        cur_domain = struct.unpack('<Q', domain_raw)[0]
        anchor = abc_file + 0x30
        domains: list[tuple[int, int]] = []
        seen_doms: set[int] = set()
        while cur_domain and cur_domain not in seen_doms and len(domains) < 8:
            if cur_domain & 7:
                break
            seen_doms.add(cur_domain)
            dom_raw = io.read(cur_domain, 0x38, anchor, cur_domain, 0x38)
            if struct.unpack_from('<Q', dom_raw, 0)[0] != module_base + _FM_DOMAIN_VT['domain']:
                break
            parent, table = struct.unpack_from('<2Q', dom_raw, 0x28)
            domains.append((cur_domain, table))
            anchor, cur_domain = cur_domain + 0x28, parent
        domain_walk_complete = (cur_domain == 0)

        found_desc: tuple[int, int] | None = None
        all_tables_valid = True
        for d_addr, table in reversed(domains):
            if not table:
                continue
            if table & 7:
                all_tables_valid = False
                continue
            used, mask = struct.unpack('<2Q', io.read(table, 16, d_addr + 0x30, table, 16))
            if mask >= 8192 or ((mask + 1) & mask) or used > mask + 1:
                all_tables_valid = False
                continue
            bucket = _FOCUS_MANAGER_DOMAIN_HASH & mask
            idx = bucket
            seen_idx: set[int] = set()
            table_span = 16 + 40 * (mask + 1)
            while 0 <= idx <= mask and idx not in seen_idx:
                seen_idx.add(idx)
                entry = table + 16 + 40 * idx
                raw = io.read(entry, 40, d_addr + 0x30, table, table_span)
                nxt, stored_bucket, key1, key2, val = struct.unpack('<q4Q', raw)
                if nxt == -2 or stored_bucket != bucket:
                    break
                if key1 and not (key1 & 7) and val and not (val & 7):
                    s_raw = io.read(key1, 40, entry + 16, key1, 40)
                    dptr = struct.unpack_from('<Q', s_raw, 0)[0]
                    sln = struct.unpack_from('<I', s_raw, 0x20)[0]
                    if sln == 12 and dptr and not (dptr & 7):
                        if io.read(dptr, 12, key1, dptr, 12) == b'FocusManager':
                            # Confirm namespace URI == 'core.focus' (kind_low4 == 0).
                            if key2 and not (key2 & 7):
                                ns_raw = io.read(key2, 0x40, entry + 24, key2, 0x40)
                                if (struct.unpack_from('<Q', ns_raw, 0)[0] == module_base + _FM_DOMAIN_VT['namespace']
                                        and (ns_raw[0x28] & 0x0f) == 0):
                                    uri_node = struct.unpack_from('<Q', ns_raw, 0x38)[0]
                                    if uri_node and not (uri_node & 7):
                                        u_raw = io.read(uri_node, 40, key2 + 0x38, uri_node, 40)
                                        u_ptr = struct.unpack_from('<Q', u_raw, 0)[0]
                                        u_ln = struct.unpack_from('<I', u_raw, 0x20)[0]
                                        if u_ln == 10 and u_ptr and not (u_ptr & 7):
                                            if io.read(u_ptr, 10, uri_node, u_ptr, 10) == b'core.focus':
                                                found_desc = (val, entry + 32)
                                                break
                if nxt == -1:
                    break
                idx = nxt
                if not (0 <= idx <= mask) or idx in seen_idx:
                    all_tables_valid = False
                    break
            if found_desc is not None:
                break

        if found_desc is None:
            if domains and domain_walk_complete and all_tables_valid:
                return {'absent': True, 'root_display': root_display}
            return None
        desc, desc_slot = found_desc
        desc_vt_raw, fm_it_raw = _io_read_many(io, (
            (desc, 8, desc_slot, desc, 0xf0),
            (desc + 0xd8, 8, desc_slot, desc, 0xf0),
        ))
        if struct.unpack('<Q', desc_vt_raw)[0] != module_base + _FM_DOMAIN_VT['class_descriptor']:
            return None
        fm_it = struct.unpack('<Q', fm_it_raw)[0]
        if not fm_it or (fm_it & 7):
            return None
        fm_it_vt_raw, fm_cls_raw = _io_read_many(io, (
            (fm_it, 8, desc + 0xd8, fm_it, 0xf0),
            (fm_it + 0xa8, 8, desc + 0xd8, fm_it, 0xf0),
        ))
        if struct.unpack('<Q', fm_it_vt_raw)[0] != module_base + _FM_DOMAIN_VT['instance_traits']:
            return None
        qname = _qualified_class_name(io.read, build_id=BUILD_ID, module_base=module_base,
                                      traits=fm_it, traits_owner_slot=desc + 0xd8)
        if qname.get('qualified_name') != 'core.focus::FocusManager':
            return None
        fm_cls = struct.unpack('<Q', fm_cls_raw)[0]
        if not fm_cls or (fm_cls & 7):
            return None
        fm_cls_slot = fm_it + 0xa8
        cls_vt_raw, cls_desc_raw = _io_read_many(io, (
            (fm_cls, 8, fm_cls_slot, fm_cls, 4096),
            (fm_cls + 0x28, 8, fm_cls_slot, fm_cls, 4096),
        ))
        if (struct.unpack('<Q', cls_vt_raw)[0] != module_base + _FM_VT_CLASS
                or struct.unpack('<Q', cls_desc_raw)[0] != desc):
            return None
        read_many_fn = getattr(io, 'read_many', None)
        if not callable(read_many_fn):
            read_many_fn = None
        cls_cat = _catalog_slots(
            io.read, build_id=BUILD_ID, instance=fm_cls, instance_owner_slot=fm_cls_slot,
            traits=desc, instance_span=4096, max_depth=8, max_slots=128, read_values=False,
            read_many=read_many_fn,
        )
        inst_offset: int | None = None
        for cont in cls_cat.get('containers', ()):
            for row in cont.get('slots', ()):
                if row.get('name') == 'instance' and row.get('storage_kind') == 3:
                    off = row.get('offset_or_index')
                    if type(off) is int and 0x30 <= off <= 4088:
                        inst_offset = off
                        break
            if inst_offset is not None:
                break
        if inst_offset is None:
            return None
        fm_inst = struct.unpack('<Q', io.read(fm_cls + inst_offset, 8, fm_cls_slot, fm_cls, 4096))[0]
        if not fm_inst or (fm_inst & 7):
            return None
        inst_cat = _catalog_slots(
            io.read, build_id=BUILD_ID, instance=fm_inst, instance_owner_slot=fm_cls + inst_offset,
            traits=fm_it, instance_span=4096, max_depth=8, max_slots=128, read_values=False,
            read_many=read_many_fn,
        )
        cf_offset: int | None = None
        for cont in inst_cat.get('containers', ()):
            for row in cont.get('slots', ()):
                if row.get('name') == '_currentFocus' and row.get('storage_kind') == 3:
                    off = row.get('offset_or_index')
                    if type(off) is int and 0x30 <= off <= 4088:
                        cf_offset = off
                        break
            if cf_offset is not None:
                break
        if cf_offset is None:
            return None
        return {
            'fm_cls': fm_cls,
            'fm_cls_slot': fm_cls_slot,
            'fm_it': fm_it,
            'inst_offset': inst_offset,
            'cf_offset': cf_offset,
            'fm_inst': fm_inst,
            'fm_inst_slot': fm_cls + inst_offset,
        }
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None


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

    # Cold walk from foc_node.parent up to root_display (1 read per hop, then batched metadata).
    raw_chain: list[dict[str, Any]] = []
    seen: set[int] = {foc_node['address']}
    cur = parent_addr
    slot = first_owner_slot
    expected_vt = module_base + VT['container']
    reached_root = False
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
    if (cache is None
            or io is None
            or not callable(getattr(io, 'read_many', None))
            or getattr(getattr(io, 'session', None), 'supports_read_batch', False) is not True
            or 'holder' not in chain):
        return None
    holder = number(chain['holder'])
    root_display = number(chain['root'])

    fm = cache.focus_managers.get(holder, _NO_FOCUS_MANAGER)
    if fm is _NO_FOCUS_MANAGER or not isinstance(fm, dict) or fm.get('root_display') not in (None, root_display):
        fm = _resolve_focus_manager_for_root(io, graph.base, root, root_display=root_display)
        if fm is not None:
            if fm.get('root_display') is None:
                fm['root_display'] = root_display
            cache.focus_managers[holder] = fm
        else:
            cache.focus_managers.pop(holder, None)
    if fm is None or fm.get('absent') is True:
        return None

    try:
        fm_inst_slot = fm['fm_cls'] + fm['inst_offset']
        cached_fm_inst = fm.get('fm_inst')
        fm_inst: int | None = None
        it_raw: bytes | None = None
        cf_raw: bytes | None = None
        if type(cached_fm_inst) is int and cached_fm_inst > 0 and not (cached_fm_inst & 7):
            try:
                inst_raw, it_raw, cf_raw = _io_read_many(io, (
                    (fm_inst_slot, 8, fm['fm_cls_slot'], fm['fm_cls'], 4096),
                    (cached_fm_inst + 0x28, 8, fm_inst_slot, cached_fm_inst, 4096),
                    (cached_fm_inst + fm['cf_offset'], 8, fm_inst_slot, cached_fm_inst, 4096),
                ))
                live_fm_inst = struct.unpack('<Q', inst_raw)[0]
                if live_fm_inst != cached_fm_inst:
                    fm.pop('fm_inst', None)
                    it_raw = cf_raw = None
                    if not live_fm_inst or (live_fm_inst & 7):
                        return None
                    fm_inst = live_fm_inst
                else:
                    fm_inst = cached_fm_inst
            except (UIReadAborted, PacketAnchorChanged):
                raise
            except NativeReadError:
                fm.pop('fm_inst', None)
                fm_inst = None
                it_raw = cf_raw = None
        if fm_inst is None:
            fm_inst_raw = io.read(
                fm_inst_slot, 8, fm['fm_cls_slot'], fm['fm_cls'], 4096,
            )
            fm_inst = struct.unpack('<Q', fm_inst_raw)[0]
            if not fm_inst or (fm_inst & 7):
                return None
        if it_raw is None or cf_raw is None:
            it_raw, cf_raw = _io_read_many(io, (
                (fm_inst + 0x28, 8, fm_inst_slot, fm_inst, 4096),
                (fm_inst + fm['cf_offset'], 8, fm_inst_slot, fm_inst, 4096),
            ))
            fm['fm_inst'] = fm_inst
            fm['fm_inst_slot'] = fm_inst_slot
        if struct.unpack('<Q', it_raw)[0] != fm['fm_it']:
            cache.focus_managers.pop(holder, None)
            return None
        cur_focus = struct.unpack('<Q', cf_raw)[0]
        if not cur_focus or (cur_focus & 7):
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
         ('_infocus', 'boolean'), ('_editing', 'boolean'),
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
    if f_self is None and _short_class_name(foc_cls) == 'RefineryButton':
        f_self = _read_field_fast(graph, foc_obj, '_inFocus', 'boolean', cache)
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

    short_cls = _short_class_name(foc_cls)
    if short_cls in _LINEAR_FOCUS_HANDLER_FIELDS:
        hp_hit = _check_hud_popup_focus(
            graph, foc_node, foc_obj, cache=cache,
            section_name=section_name, section_label=section_label, popup_label=popup_label,
            handler_field=_LINEAR_FOCUS_HANDLER_FIELDS[short_cls],
            short_cls=short_cls, root_class=root_class,
            ancestors=ancestors, focused_index=focused_index,
            hud_popup_seen=hud_popup_seen,
        )
        if hp_hit is not None:
            return hp_hit
        if short_cls == 'HUDPopup':
            if hud_popup_seen:
                fb_hit = hud_popup_seen[-1].get('fallback_hit')
                if fb_hit is not None:
                    return fb_hit
            return None
    if short_cls == 'FireGroupRow':
        return _check_fire_group_row_focus(
            graph, foc_node, cache=cache, ancestors=ancestors,
            section_name=section_name, section_label=section_label,
            popup_label=popup_label, focused_index=focused_index,
        )

    if f_self is True:
        hit = _extract_focused_node_hit(
            graph, foc_node, foc_obj, foc_cls,
            cache=cache, root_class=root_class,
            section_name=section_name, section_label=section_label,
            popup_label=popup_label, focused_index=focused_index,
            ancestors=ancestors,
            start_node=(ancestors[0][0] if (root_class == 'MapUIApp' and ancestors) else None),
        )
        if hit is not None:
            return hit

    if f_child is True or short_cls in (
        'VerticleScrollingList', 'ScrollingList', 'HorizontalScrollingList',
        'HMenu', 'VMenu', 'List', 'PopUp', 'ModuleManagementPopup', 'RefineryBinsPanel',
    ):
        return _walk_focus_tree(
            graph, foc_node, cache=cache, root_class=root_class,
            in_focus_scope=True,
            section_name=section_name, section_label=section_label,
            popup_label=popup_label, focused_index=focused_index,
            ancestors=ancestors, section_seen=section_seen,
            hud_popup_seen=hud_popup_seen,
        )
    return None
