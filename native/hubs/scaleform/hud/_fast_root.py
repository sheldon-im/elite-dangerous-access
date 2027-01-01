"""Fail-closed 1-batch HUD/overlay fast-root validation and batched field/ref helpers."""
from __future__ import annotations

import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.packet_session import number
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform.memory import (
    _cached_class_name,
    _read_field_fast,
    _read_fields_fast,
    _read_many_chunked,
    _read_number_field,
    _read_reference_fast,
    _read_references_fast,
)
from native.hubs.scaleform.models import UIReadAborted, UISessionCache
from native.hubs.scaleform.resources import _read_resource_chain_fast
from native.hubs.scaleform.constants import scaleform_profile_for


def _batch_fields(
    graph: DiscoveryPacket,
    item: dict,
    specs: tuple[tuple[str, str], ...],
    cache: UISessionCache | None,
    *,
    single_fn=_read_field_fast,
    number_fn=_read_number_field,
) -> dict[str, Any]:
    """Batch scalar field reads via _read_fields_fast unless module helpers are monkeypatched."""
    if single_fn is _read_field_fast and number_fn is _read_number_field:
        return _read_fields_fast(graph, item, specs, cache)
    out: dict[str, Any] = {}
    for name, kind in specs:
        if kind == 'number' and number_fn is not _read_number_field:
            out[name] = number_fn(graph, item, name, cache)
        else:
            out[name] = single_fn(graph, item, name, kind, cache)
    return out


def _batch_refs(
    graph: DiscoveryPacket,
    item: dict,
    field_names: tuple[str | tuple[str, bool], ...] | list[str | tuple[str, bool]],
    cache: UISessionCache | None,
    *,
    text: bool = False,
    single_fn=_read_reference_fast,
) -> dict[str, dict | None]:
    """Batch DisplayObject reference reads via _read_references_fast unless monkeypatched."""
    if single_fn is _read_reference_fast:
        return _read_references_fast(graph, item, field_names, cache, text=text)
    out: dict[str, dict | None] = {}
    for spec in field_names:
        if isinstance(spec, tuple):
            fname, is_text = spec[0], bool(spec[1])
        else:
            fname, is_text = spec, text
        if is_text:
            out[fname] = single_fn(graph, item, fname, cache, text=True)
        else:
            out[fname] = single_fn(graph, item, fname, cache)
    return out


def _pack_scheduler_records(records_raw: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> tuple[dict[str, Any], ...] | None:
    if not records_raw:
        return None
    snaps: list[dict[str, Any]] = []
    for rrow in records_raw:
        vecs = rrow.get('vectors')
        if not isinstance(vecs, dict):
            return None
        pv, dv = vecs.get('pending'), vecs.get('dispatch')
        if not isinstance(pv, dict) or not isinstance(dv, dict):
            return None
        vec_raw = struct.pack(
            '<6Q',
            pv['capacity'], pv['count'], number(pv['address']),
            dv['capacity'], dv['count'], number(dv['address']),
        )
        snaps.append({
            'record': number(rrow['record']),
            'record_slot': number(rrow['record_owner_slot']),
            'vectors_raw': vec_raw,
        })
    return tuple(snaps)


def capture_hud_fast_entry(
    io,
    module_base: int,
    registry: dict[str, Any] | None,
    targets: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    all_settled: bool = True,
    missing_optional: bool = False,
) -> dict[str, Any] | None:
    """Capture verified scheduler, button-group, and target-root metadata for H20 fast validation."""
    if not all_settled or not targets or not isinstance(registry, dict):
        return None
    if (not callable(getattr(io, 'read_many', None))
            or not callable(getattr(io, 'module_read', None))
            or getattr(getattr(io, 'session', None), 'supports_read_batch', False) is not True):
        return None
    bg_meta = getattr(io, '_button_group_meta', None)
    comps = registry.get('components') or ()
    if not isinstance(bg_meta, dict) or not bg_meta:
        return None
    if missing_optional and len(bg_meta) != len(comps):
        return None
    reg_groups = registry.get('groups') or ()
    if not reg_groups or not reg_groups[0].get('row_address'):
        return None
    rec_snapshots = _pack_scheduler_records(registry.get('records') or ())
    if not rec_snapshots:
        return None

    norm_targets: list[dict[str, Any]] = []
    target_mgrs: set[int] = set()
    for t in targets:
        res = t.get('res')
        node_addr = t.get('node_addr')
        res_slot = t.get('res_slot', (node_addr + 16) if type(node_addr) is int else None)
        mgr = t.get('mgr')
        expected_root = t.get('expected_root')
        expected_cls = t.get('expected_cls')
        if (type(res) is not int or type(node_addr) is not int or type(res_slot) is not int
                or type(mgr) is not int or type(expected_root) is not int or not expected_cls):
            return None
        if mgr not in bg_meta:
            return None
        target_mgrs.add(mgr)
        norm_targets.append({
            'comp_idx': int(t.get('comp_idx', 0)),
            'res': res,
            'node_addr': node_addr,
            'res_slot': res_slot,
            'mgr': mgr,
            'expected_root': expected_root,
            'expected_holder': t.get('expected_holder'),
            'expected_cls': str(expected_cls),
        })

    groups_tuple = tuple(bg_meta.values()) if missing_optional else tuple(bg_meta[m] for m in sorted(target_mgrs))

    return {
        'module_base': module_base,
        'group_count': registry['group_count'],
        'group_array': number(reg_groups[0]['row_address']),
        'records': rec_snapshots,
        'groups': groups_tuple,
        'targets': tuple(norm_targets),
        'holders': frozenset(t['expected_holder'] for t in norm_targets if t['expected_holder'] is not None),
        'resources': frozenset(t['res'] for t in norm_targets),
        'missing_optional': bool(missing_optional),
    }


def validate_hud_roots_fast(
    io,
    module_base: int,
    cache: UISessionCache | None,
    hud_key: str,
    *,
    read_chain_fn=_read_resource_chain_fast,
    class_name_fn=_cached_class_name,
    packet_cls=DiscoveryPacket,
) -> dict[str, Any] | None:
    """Fail-closed H20 fast-root verification for cached HUD/overlay apps.

    Verifies the scheduler registry header, all record pending/dispatch vectors,
    all button-group settled headers and doubly-linked list nodes in ONE batched
    read, then validates each cached target root via ``_read_resource_chain_fast``
    (preserving separate vtable + deep-offset reads) and checks its live class.
    Returns ``None`` on any mismatch, unsettled group, or holder/root/class change.
    """
    if cache is None:
        return None
    fast = cache.hud_roots_fast.get(hud_key)
    if fast is None:
        return None
    if (fast.get('module_base') != module_base
            or not callable(getattr(io, 'read_many', None))
            or not callable(getattr(io, 'module_read', None))
            or getattr(getattr(io, 'session', None), 'supports_read_batch', False) is not True):
        if fast.get('module_base') != module_base:
            cache.hud_roots_fast.pop(hud_key, None)
        return None

    try:
        _profile = scaleform_profile_for(io)
        if _profile is None:
            return None
        _reg_rva = _profile.registry_rva
        hdr = io.module_read(_reg_rva + 0x30, 16)
        g_count, g_array = struct.unpack('<2Q', hdr)
        if g_count != fast['group_count'] or g_array != fast['group_array']:
            cache.hud_roots_fast.pop(hud_key, None)
            return None

        records = fast['records']
        groups = fast['groups']
        keys: list[tuple[int, int, int, int, int]] = []
        for rec in records:
            keys.append((rec['record'] + 0x18, 0x30, rec['record_slot'], rec['record'], 0x50))
        for grp in groups:
            keys.append((grp['manager'] + 0x5b0, 0x60, grp['manager_slot'], grp['manager'], 0x798))
            tmasks = grp.get('list_node_tmasks')
            has_tmasks = isinstance(tmasks, tuple) and len(tmasks) == len(grp['list_nodes'])
            for node_addr, node_slot, _f, _p, item in grp['list_nodes']:
                keys.append((node_addr, 24, node_slot, node_addr, 24))
                if has_tmasks:
                    keys.append((item + 0xE0, 8, node_addr + 16, item, 0x3b0))

        raws = _read_many_chunked(io, tuple(keys))
        idx = 0
        for rec in records:
            if raws[idx] != rec['vectors_raw']:
                cache.hud_roots_fast.pop(hud_key, None)
                return None
            idx += 1

        expected_group_head = (module_base + _profile.button_group_vtable_rva, 1, 2, 4, 8)
        for grp in groups:
            graw = raws[idx]
            idx += 1
            if (len(graw) != 0x60
                    or struct.unpack_from('<5Q', graw, 0) != expected_group_head
                    or struct.unpack_from('<2Q', graw, 0x28) != (grp['first'], grp['last'])
                    or graw[0x38] != 0
                    or struct.unpack_from('<I', graw, 0x3c)[0] != grp['stored_target_count']):
                cache.hud_roots_fast.pop(hud_key, None)
                return None
            tmasks = grp.get('list_node_tmasks')
            has_tmasks = isinstance(tmasks, tuple) and len(tmasks) == len(grp['list_nodes'])
            for n_idx, (_node_addr, _node_slot, exp_f, exp_p, exp_item) in enumerate(grp['list_nodes']):
                nraw = raws[idx]
                idx += 1
                if len(nraw) != 24 or struct.unpack_from('<3Q', nraw, 0) != (exp_f, exp_p, exp_item):
                    cache.hud_roots_fast.pop(hud_key, None)
                    return None
                if has_tmasks:
                    fraw = raws[idx]
                    idx += 1
                    if len(fraw) != 8 or bool(struct.unpack('<Q', fraw)[0] & 0x08) != tmasks[n_idx]:
                        cache.hud_roots_fast.pop(hud_key, None)
                        return None

        resolved_targets: list[dict[str, Any]] = []
        for tgt in fast['targets']:
            res = tgt['res']
            chain = read_chain_fn(io, module_base, res, tgt['res_slot'], tgt['mgr'])
            root_addr = number(chain['root'])
            holder_addr = number(chain['holder']) if 'holder' in chain else None
            if root_addr != tgt['expected_root'] or holder_addr != tgt['expected_holder']:
                cache.invalidate_resource(res, clear_traits=True)
                cache.hud_roots_fast.pop(hud_key, None)
                return None
            graph = packet_cls(io, module_base)
            root = graph.from_display(root_addr, number(chain['root_owner_slot']))
            cls = class_name_fn(graph, root, cache)
            if cls != tgt['expected_cls']:
                if cls:
                    cache.set_resource_class(res, cls, root_addr, holder_addr=holder_addr)
                cache.hud_roots_fast.pop(hud_key, None)
                return None
            resolved_targets.append({
                'comp_idx': tgt['comp_idx'],
                'res': res,
                'chain': chain,
                'root_addr': root_addr,
                'holder_addr': holder_addr,
                'graph': graph,
                'root': root,
                'cls': cls,
            })
        return {
            'targets': resolved_targets,
            'missing_optional': bool(fast.get('missing_optional')),
        }
    except UIReadAborted:
        raise
    except (PacketAnchorChanged, NativeReadError):
        cache.hud_roots_fast.pop(hud_key, None)
        raise
    except Exception:
        cache.hud_roots_fast.pop(hud_key, None)
        return None
