"""Read-only Scaleform root manager resolver (FocusManager, InvalidationManager, PopUpManager)."""
from __future__ import annotations

import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.hubs.scaleform.as3_catalog import (
    catalog_slots as _catalog_slots,
    qualified_class_name as _qualified_class_name,
)
from native.hubs.scaleform.constants import scaleform_profile_for
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform.memory import _io_read_many
from native.hubs.scaleform.models import UIReadAborted
from native.hubs.scaleform.resources import _scaleform_hash24


def _domain_hash(name: str, namespace: str) -> int:
    return _scaleform_hash24(name.encode('ascii')) ^ (_scaleform_hash24(namespace.encode('ascii')) << 2)


_FOCUS_MANAGER_HASH = _domain_hash('FocusManager', 'core.focus')
_INVALIDATION_MANAGER_HASH = _domain_hash('InvalidationManager', 'core.managers')
_POPUP_MANAGER_HASH = _domain_hash('PopUpManager', 'core.managers')
# Matches native/as3_catalog.py KINDS: 3=reference_wrapper, 4=object_pointer, 5=boolean, 6=int32, 7=uint32.
_STORAGE_REF = (3, 4)
_STORAGE_BOOL = 5
_STORAGE_INT = (6, 7)


def _collect_domains(io, module_base: int, root: dict) -> tuple[list[tuple[int, int]], bool] | None:
    """Walk root.traits -> global -> global_traits -> abc_file -> Domain chain once per SWF holder."""
    profile = scaleform_profile_for(io)
    if profile is None:
        return None
    traits = root['traits']
    traits_slot = root['as3'] + 0x28
    global_obj = struct.unpack('<Q', io.read(traits + 0xe8, 8, traits_slot, traits, 0xf0))[0]
    if not global_obj or (global_obj & 7):
        return None
    g_vt_raw, gt_raw = _io_read_many(io, (
        (global_obj, 8, traits + 0xe8, global_obj, 0x30),
        (global_obj + 0x28, 8, traits + 0xe8, global_obj, 0x30),
    ))
    g_vt, gt = struct.unpack('<Q', g_vt_raw)[0], struct.unpack('<Q', gt_raw)[0]
    if g_vt != module_base + profile.vt_global or not gt or (gt & 7):
        return None
    gt_vt_raw, abc_raw = _io_read_many(io, (
        (gt, 8, global_obj + 0x28, gt, 0x108),
        (gt + 0x100, 8, global_obj + 0x28, gt, 0x108),
    ))
    if struct.unpack('<Q', gt_vt_raw)[0] != module_base + profile.vt_global_traits:
        return None
    abc_file = struct.unpack('<Q', abc_raw)[0]
    if not abc_file or (abc_file & 7):
        return None
    file_vt_raw, domain_raw = _io_read_many(io, (
        (abc_file, 8, gt + 0x100, abc_file, 0x148),
        (abc_file + 0x30, 8, gt + 0x100, abc_file, 0x148),
    ))
    if struct.unpack('<Q', file_vt_raw)[0] != module_base + profile.focus_domain_vt['file']:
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
        if struct.unpack_from('<Q', dom_raw, 0)[0] != module_base + profile.focus_domain_vt['domain']:
            break
        parent, table = struct.unpack_from('<2Q', dom_raw, 0x28)
        domains.append((cur_domain, table))
        anchor, cur_domain = cur_domain + 0x28, parent
    return domains, (cur_domain == 0)


def _lookup_domain_class_desc(
    io,
    module_base: int,
    domains: list[tuple[int, int]],
    *,
    class_name: str,
    namespace_uri: str,
    dom_hash: int,
) -> tuple[tuple[int, int] | None, bool]:
    """Lookup (class_descriptor_ptr, owner_slot) in the domain hash tables."""
    profile = scaleform_profile_for(io)
    if profile is None:
        return None, False
    name_bytes = class_name.encode('ascii')
    ns_bytes = namespace_uri.encode('ascii')
    name_len = len(name_bytes)
    ns_len = len(ns_bytes)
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
        bucket = dom_hash & mask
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
                if sln == name_len and dptr and not (dptr & 7):
                    if io.read(dptr, name_len, key1, dptr, name_len) == name_bytes:
                        if key2 and not (key2 & 7):
                            ns_raw = io.read(key2, 0x40, entry + 24, key2, 0x40)
                            if (struct.unpack_from('<Q', ns_raw, 0)[0] == module_base + profile.focus_domain_vt['namespace']
                                    and (ns_raw[0x28] & 0x0f) == 0):
                                uri_node = struct.unpack_from('<Q', ns_raw, 0x38)[0]
                                if uri_node and not (uri_node & 7):
                                    u_raw = io.read(uri_node, 40, key2 + 0x38, uri_node, 40)
                                    u_ptr = struct.unpack_from('<Q', u_raw, 0)[0]
                                    u_ln = struct.unpack_from('<I', u_raw, 0x20)[0]
                                    if u_ln == ns_len and u_ptr and not (u_ptr & 7):
                                        if io.read(u_ptr, ns_len, uri_node, u_ptr, ns_len) == ns_bytes:
                                            return (val, entry + 32), all_tables_valid
            if nxt == -1:
                break
            idx = nxt
            if not (0 <= idx <= mask) or idx in seen_idx:
                all_tables_valid = False
                break
    return None, all_tables_valid


def _find_slot_offsets_with_kinds(
    cat: dict,
    wanted: dict[str, int | tuple[int, ...]],
) -> tuple[dict[str, int], dict[str, int]]:
    """Return ({slot_name: byte_offset}, {slot_name: storage_kind}) for matching slots."""
    found: dict[str, int] = {}
    found_kinds: dict[str, int] = {}
    for cont in cat.get('containers', ()):
        for row in cont.get('slots', ()):
            sname = row.get('name')
            if sname not in wanted or sname in found:
                continue
            expected = wanted[sname]
            kinds = expected if isinstance(expected, tuple) else (expected,)
            sk = row.get('storage_kind')
            if sk in kinds:
                off = row.get('offset_or_index')
                if type(off) is int and 0x30 <= off <= 4088:
                    found[sname] = off
                    found_kinds[sname] = sk
    return found, found_kinds


def _find_slot_offsets(cat: dict, wanted: dict[str, int | tuple[int, ...]]) -> dict[str, int]:
    """Return {slot_name: byte_offset} for matching storage_kind values in a traits catalog."""
    found, _ = _find_slot_offsets_with_kinds(cat, wanted)
    return found


def _resolve_singleton_manager(
    io,
    module_base: int,
    domains: list[tuple[int, int]],
    *,
    class_name: str,
    namespace_uri: str,
    dom_hash: int,
    inst_slots: dict[str, int | tuple[int, ...]],
    required_inst_slots: tuple[str, ...],
) -> tuple[dict[str, Any] | None, bool]:
    """Resolve a Scaleform singleton manager class and its instance slot offsets."""
    profile = scaleform_profile_for(io)
    if profile is None:
        return None, False
    qtarget = f'{namespace_uri}::{class_name}'
    found_desc, all_tables_valid = _lookup_domain_class_desc(
        io, module_base, domains,
        class_name=class_name, namespace_uri=namespace_uri, dom_hash=dom_hash,
    )
    if found_desc is None:
        return None, all_tables_valid
    desc, desc_slot = found_desc
    desc_vt_raw, it_raw = _io_read_many(io, (
        (desc, 8, desc_slot, desc, 0xf0),
        (desc + 0xd8, 8, desc_slot, desc, 0xf0),
    ))
    if struct.unpack('<Q', desc_vt_raw)[0] != module_base + profile.focus_domain_vt['class_descriptor']:
        return None, False
    it_ptr = struct.unpack('<Q', it_raw)[0]
    if not it_ptr or (it_ptr & 7):
        return None, False
    it_vt_raw, cls_raw = _io_read_many(io, (
        (it_ptr, 8, desc + 0xd8, it_ptr, 0xf0),
        (it_ptr + 0xa8, 8, desc + 0xd8, it_ptr, 0xf0),
    ))
    if struct.unpack('<Q', it_vt_raw)[0] != module_base + profile.focus_domain_vt['instance_traits']:
        return None, False
    _bid = profile.build_id
    qname = _qualified_class_name(
        io.read, build_id=_bid, module_base=module_base,
        traits=it_ptr, traits_owner_slot=desc + 0xd8,
    )
    if qname.get('qualified_name') != qtarget:
        return None, False
    cls_ptr = struct.unpack('<Q', cls_raw)[0]
    if not cls_ptr or (cls_ptr & 7):
        return None, False
    cls_slot = it_ptr + 0xa8
    cls_vt_raw, cls_desc_raw = _io_read_many(io, (
        (cls_ptr, 8, cls_slot, cls_ptr, 4096),
        (cls_ptr + 0x28, 8, cls_slot, cls_ptr, 4096),
    ))
    if (struct.unpack('<Q', cls_vt_raw)[0] != module_base + profile.vt_class
            or struct.unpack('<Q', cls_desc_raw)[0] != desc):
        return None, False
    read_many_fn = getattr(io, 'read_many', None)
    if not callable(read_many_fn):
        read_many_fn = None
    cls_cat = _catalog_slots(
        io.read, build_id=_bid, instance=cls_ptr, instance_owner_slot=cls_slot,
        traits=desc, instance_span=4096, max_depth=8, max_slots=128, read_values=False,
        read_many=read_many_fn,
    )
    cls_offs = _find_slot_offsets(cls_cat, {'instance': _STORAGE_REF})
    inst_offset = cls_offs.get('instance')
    if inst_offset is None:
        return None, False
    inst_ptr = struct.unpack('<Q', io.read(cls_ptr + inst_offset, 8, cls_slot, cls_ptr, 4096))[0]
    if not inst_ptr or (inst_ptr & 7):
        return None, False
    inst_cat = _catalog_slots(
        io.read, build_id=_bid, instance=inst_ptr, instance_owner_slot=cls_ptr + inst_offset,
        traits=it_ptr, instance_span=4096, max_depth=8, max_slots=128, read_values=False,
        read_many=read_many_fn,
    )
    offs, kinds = _find_slot_offsets_with_kinds(inst_cat, inst_slots)
    if any(req not in offs for req in required_inst_slots):
        return None, False
    return {
        'cls': cls_ptr,
        'cls_slot': cls_slot,
        'it': it_ptr,
        'inst_offset': inst_offset,
        'inst': inst_ptr,
        'inst_slot': cls_ptr + inst_offset,
        'offsets': offs,
        'kinds': kinds,
    }, True


def resolve_root_managers_for_root(
    io,
    module_base: int,
    root: dict,
    *,
    root_display: int | None = None,
) -> dict[str, Any] | None:
    """Resolve FocusManager, InvalidationManager, and PopUpManager once per SWF holder."""
    if root_display is None:
        root_display = root.get('display')
    try:
        dom_res = _collect_domains(io, module_base, root)
        if dom_res is None:
            return None
        domains, domain_walk_complete = dom_res

        fm_meta, fm_tables_ok = _resolve_singleton_manager(
            io, module_base, domains,
            class_name='FocusManager', namespace_uri='core.focus', dom_hash=_FOCUS_MANAGER_HASH,
            inst_slots={
                '_currentFocus': _STORAGE_REF,
                '_focusLockedGlobally': _STORAGE_BOOL,
                '_focusLockedAbove': _STORAGE_REF,
            },
            required_inst_slots=('_currentFocus',),
        )
        if fm_meta is None:
            if domains and domain_walk_complete and fm_tables_ok:
                fm_entry: dict[str, Any] | None = {'absent': True, 'root_display': root_display}
            else:
                return None
        else:
            offs = fm_meta['offsets']
            fm_entry = {
                'root_display': root_display,
                'fm_cls': fm_meta['cls'],
                'fm_cls_slot': fm_meta['cls_slot'],
                'fm_it': fm_meta['it'],
                'inst_offset': fm_meta['inst_offset'],
                'cf_offset': offs['_currentFocus'],
                'fm_inst': fm_meta['inst'],
                'fm_inst_slot': fm_meta['inst_slot'],
            }
            if '_focusLockedGlobally' in offs:
                fm_entry['lock_glob_offset'] = offs['_focusLockedGlobally']
            if '_focusLockedAbove' in offs:
                fm_entry['lock_above_offset'] = offs['_focusLockedAbove']

        inv_entry: dict[str, Any] | None = None
        pop_entry: dict[str, Any] | None = None
        try:
            inv_meta, _ = _resolve_singleton_manager(
                io, module_base, domains,
                class_name='InvalidationManager', namespace_uri='core.managers',
                dom_hash=_INVALIDATION_MANAGER_HASH,
                inst_slots={'_numInvalidComponents': _STORAGE_INT, '_isValidating': _STORAGE_BOOL},
                required_inst_slots=(),
            )
            if inv_meta is not None and inv_meta['offsets']:
                inv_meta['num_invalid_unsigned'] = (
                    inv_meta.get('kinds', {}).get('_numInvalidComponents') == 7
                )
                inv_entry = inv_meta
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            inv_entry = None
        try:
            pop_meta, _ = _resolve_singleton_manager(
                io, module_base, domains,
                class_name='PopUpManager', namespace_uri='core.managers',
                dom_hash=_POPUP_MANAGER_HASH,
                inst_slots={'container': _STORAGE_REF},
                required_inst_slots=('container',),
            )
            if pop_meta is not None:
                pop_entry = pop_meta
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            pop_entry = None

        return {
            'root_display': root_display,
            'focus_manager': fm_entry,
            'invalidation_manager': inv_entry,
            'popup_manager': pop_entry,
        }
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None


def resolve_focus_manager_for_root(
    io,
    module_base: int,
    root: dict,
    *,
    root_display: int | None = None,
) -> dict[str, Any] | None:
    """Backward-compatible wrapper returning the FocusManager dict for a root."""
    bundle = resolve_root_managers_for_root(io, module_base, root, root_display=root_display)
    if bundle is None:
        return None
    return bundle.get('focus_manager')


def build_root_gate_read_keys(
    fm: dict[str, Any],
    fm_inst: int,
    fm_inst_slot: int,
    inv_meta: dict[str, Any] | None,
) -> tuple[list[tuple[int, int, int, int, int]], dict[str, int]]:
    """Build extra batch-read keys for FocusManager lock flags and InvalidationManager state."""
    keys: list[tuple[int, int, int, int, int]] = []
    pos: dict[str, int] = {}
    lg_off = fm.get('lock_glob_offset')
    if type(lg_off) is int:
        pos['lock_glob'] = len(keys)
        keys.append((fm_inst + lg_off, 1, fm_inst_slot, fm_inst, 4096))
    la_off = fm.get('lock_above_offset')
    if type(la_off) is int:
        pos['lock_above'] = len(keys)
        keys.append((fm_inst + la_off, 8, fm_inst_slot, fm_inst, 4096))
    if isinstance(inv_meta, dict):
        inv_inst = inv_meta.get('inst')
        inv_slot = inv_meta.get('inst_slot')
        inv_offs = inv_meta.get('offsets') or {}
        if type(inv_inst) is int and inv_inst > 0 and not (inv_inst & 7) and type(inv_slot) is int:
            pos['inv_it'] = len(keys)
            keys.append((inv_inst + 0x28, 8, inv_slot, inv_inst, 4096))
            nic_off = inv_offs.get('_numInvalidComponents')
            if type(nic_off) is int:
                pos['inv_num'] = len(keys)
                keys.append((inv_inst + nic_off, 4, inv_slot, inv_inst, 4096))
            iv_off = inv_offs.get('_isValidating')
            if type(iv_off) is int:
                pos['inv_val'] = len(keys)
                keys.append((inv_inst + iv_off, 1, inv_slot, inv_inst, 4096))
    return keys, pos


def parse_root_gate_reads(
    raws: tuple[bytes, ...] | list[bytes],
    pos: dict[str, int],
    inv_meta: dict[str, Any] | None,
) -> dict[str, Any]:
    """Decode FocusManager lock state and InvalidationManager settled state from batched raws."""
    lock_glob = False
    if 'lock_glob' in pos:
        raw = raws[pos['lock_glob']]
        if len(raw) == 1 and raw[0] in (0, 1):
            lock_glob = (raw[0] == 1)
    lock_above: int | None = None
    if 'lock_above' in pos:
        raw = raws[pos['lock_above']]
        if len(raw) == 8:
            ptr = struct.unpack('<Q', raw)[0]
            if ptr and not (ptr & 7):
                lock_above = ptr
    root_settled: bool | None = None
    if isinstance(inv_meta, dict) and 'inv_it' in pos:
        it_raw = raws[pos['inv_it']]
        if len(it_raw) == 8 and struct.unpack('<Q', it_raw)[0] == inv_meta.get('it'):
            num_invalid: int | None = None
            is_validating: bool | None = None
            if 'inv_num' in pos:
                n_raw = raws[pos['inv_num']]
                if len(n_raw) == 4:
                    fmt = '<I' if inv_meta.get('num_invalid_unsigned') else '<i'
                    val = struct.unpack(fmt, n_raw)[0]
                    if 0 <= val <= 100000:
                        num_invalid = val
            if 'inv_val' in pos:
                v_raw = raws[pos['inv_val']]
                if len(v_raw) == 1 and v_raw[0] in (0, 1):
                    is_validating = (v_raw[0] == 1)
            if num_invalid is not None or is_validating is not None:
                root_settled = (
                    (num_invalid == 0 if num_invalid is not None else True)
                    and (not is_validating if is_validating is not None else True)
                )
    return {
        'focus_locked': bool(lock_glob or lock_above is not None),
        'focus_locked_above': lock_above,
        'root_settled': root_settled,
    }


def read_root_gate_state(
    io,
    root_mgr_meta: dict[str, Any] | None,
) -> dict[str, Any]:
    """Read lock and invalidation state from a cached root manager metadata bundle."""
    empty = {'focus_locked': False, 'focus_locked_above': None, 'root_settled': None}
    if not isinstance(root_mgr_meta, dict):
        return empty
    fm = root_mgr_meta.get('focus_manager')
    if not isinstance(fm, dict) or fm.get('absent') is True:
        return empty
    fm_inst = fm.get('fm_inst')
    fm_inst_slot = fm.get('fm_inst_slot')
    if type(fm_inst) is not int or not fm_inst or (fm_inst & 7) or type(fm_inst_slot) is not int:
        return empty
    inv_meta = root_mgr_meta.get('invalidation_manager')
    keys, pos = build_root_gate_read_keys(fm, fm_inst, fm_inst_slot, inv_meta)
    if not keys:
        return empty
    try:
        raws = _io_read_many(io, tuple(keys))
        return parse_root_gate_reads(raws, pos, inv_meta)
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return empty
