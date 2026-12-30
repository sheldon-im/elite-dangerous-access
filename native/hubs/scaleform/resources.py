"""Read-only Scaleform scheduler resource discovery, root chains, and packet finalization."""
from __future__ import annotations

import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.hubs.scaleform.constants import VT
from native.collector.packet_session import number
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform.memory import _io_read_many, _valid_ptr
from native.hubs.scaleform.models import UIReadAborted, UISessionCache
from native.hubs.scaleform.constants import BUTTON_GROUP_VTABLE_RVA, COMPONENT_VTABLE_RVAS, MANAGER_VTABLE_RVA, MAX_NODES as MAX_BUTTON_NODES, RESOURCE_VTABLE_RVA


def _scaleform_hash24(data: bytes) -> int:
    """Scaleform SF::String::BernsteinHashFunctionCIS (reversed lowercase, seed 5381, low 24 bits)."""
    hval = 5381
    for byte in reversed(data.lower()):
        hval = (((hval << 5) + hval) ^ byte) & 0xFFFFFFFF
    return hval & 0xFFFFFF


_STAGE_VTABLE_RVA = 0x04EA1958


def _read_registered_resources_fast(io, module_base: int, component: dict) -> dict:
    """Fast equivalent of read_registered_buttons using span 0x3b0 and batched resource reads.

    Skips unused dispatch gates (+0x478), unused metadata headers (+0x108), and
    redundant manager/component re-reads via resource+0x100 while preserving all
    vtable, backlink, doubly-linked list, cycle, and target_count checks.
    """
    manager = _valid_ptr(number(component['manager']), 'manager')
    manager_slot = _valid_ptr(number(component['manager_owner_slot']), 'manager_slot')
    expected_component = _valid_ptr(number(component['component']), 'component')

    mgr_vt_raw = io.read(manager, 8, manager_slot, manager, 0x798)
    if struct.unpack('<Q', mgr_vt_raw)[0] != module_base + MANAGER_VTABLE_RVA:
        raise ValueError('registered_ui_manager_type_mismatch')
    mgr_comp_raw, mgr_iface_raw, group_raw = _io_read_many(io, (
        (manager + 0x760, 8, manager_slot, manager, 0x798),
        (manager + 0x790, 8, manager_slot, manager, 0x798),
        (manager + 0x5b0, 0x60, manager_slot, manager, 0x798),
    ))
    if (struct.unpack('<Q', mgr_comp_raw)[0] != expected_component
            or struct.unpack('<Q', mgr_iface_raw)[0] != expected_component + 0x58):
        raise ValueError('registered_ui_manager_component_mismatch')

    comp_vt_raws = _io_read_many(io, tuple(
        (expected_component + offset, 8, manager + 0x760, expected_component, 0x158)
        for offset, _vt in COMPONENT_VTABLE_RVAS
    ))
    for raw_vt, (_offset, expected_vt) in zip(comp_vt_raws, COMPONENT_VTABLE_RVAS):
        if struct.unpack('<Q', raw_vt)[0] != module_base + expected_vt:
            raise ValueError('registered_ui_component_type_mismatch')
    comp_mgr_raw = io.read(expected_component + 0x150, 8, manager + 0x760, expected_component, 0x158)
    if struct.unpack('<Q', comp_mgr_raw)[0] != manager:
        raise ValueError('registered_ui_component_manager_backlink_mismatch')

    if struct.unpack_from('<5Q', group_raw) != (module_base + BUTTON_GROUP_VTABLE_RVA, 1, 2, 4, 8):
        raise ValueError('registered_ui_button_group_type_or_masks_mismatch')

    group_addr = manager + 0x5b0
    sentinel = group_addr + 0x28
    first, last = struct.unpack_from('<2Q', group_raw, 0x28)
    settled = (group_raw[0x38] == 0)
    stored_target_count = struct.unpack_from('<I', group_raw, 0x3c)[0]

    if not settled:
        return {'manager': hex(manager), 'component': hex(expected_component),
                'settled': False, 'resources': []}

    if first == sentinel:
        if last != sentinel or stored_target_count != 0:
            raise ValueError('registered_ui_empty_group_inconsistent')
        try:
            bg_meta = getattr(io, '_button_group_meta', None)
            if not isinstance(bg_meta, dict):
                bg_meta = {}
                io._button_group_meta = bg_meta
            bg_meta[manager] = {
                'manager': manager,
                'manager_slot': manager_slot,
                'component': expected_component,
                'first': first,
                'last': last,
                'stored_target_count': stored_target_count,
                'list_nodes': (),
                'list_node_tmasks': (),
            }
        except Exception:
            pass
        return {'manager': hex(manager), 'component': hex(expected_component),
                'settled': True, 'resources': []}

    node, previous, slot = first, sentinel, sentinel
    seen_nodes: set[int] = set()
    seen_resources: set[int] = set()
    entries: list[tuple[int, int, int]] = []
    raw_list_nodes: list[tuple[int, int, int, int, int]] = []
    session = getattr(io, 'session', None) or io
    if getattr(session, 'supports_walk_list', False) is True and callable(getattr(session, 'walk_list', None)):
        _valid_ptr(first, 'button_node')
        wl_spec = {
            'head_addr': first,
            'owner_slot': sentinel,
            'expected_owner': first,
            'span': 24,
            'sentinel': sentinel,
            'next_off': 0,
            'prev_off': 8,
            'node_read_size': 24,
            'node_span': 24,
            'max_nodes': MAX_BUTTON_NODES,
            'anchor_mode': 'all',
        }
        call_fn = getattr(io, 'call', None)
        wl = (
            call_fn('walk_list', [MAX_BUTTON_NODES], lambda: session.walk_list(wl_spec))
            if callable(call_fn)
            else session.walk_list(wl_spec)
        )
        for wnode in wl.get('nodes') or ():
            node_addr = number(wnode['addr'])
            node_slot = number(wnode['owner_slot'])
            _valid_ptr(node_addr, 'button_node')
            if node_addr in seen_nodes:
                raise ValueError('button_node_cycle')
            seen_nodes.add(node_addr)
            following, prior, item = struct.unpack_from('<3Q', wnode['bytes'], 0)
            if prior != previous:
                raise ValueError('button_node_previous_mismatch')
            _valid_ptr(item, 'list_resource')
            if item in seen_resources:
                raise ValueError('duplicate_list_resource')
            seen_resources.add(item)
            entries.append((node_addr, item, node_addr + 16))
            raw_list_nodes.append((node_addr, node_slot, following, prior, item))
            previous = node_addr
        stop_reason = wl.get('stop_reason')
        if stop_reason == 'max_nodes':
            raise ValueError('button_node_limit')
        if stop_reason == 'cycle':
            raise ValueError('button_node_cycle')
        if stop_reason == 'backlink_mismatch':
            raise ValueError('button_node_previous_mismatch')
        if stop_reason == 'invalid_pointer':
            raise ValueError('registered_ui_invalid_button_node')
        if stop_reason not in ('sentinel', 'completed'):
            raise ValueError('registered_ui_invalid_button_node')
    else:
        while node != sentinel:
            if len(entries) >= MAX_BUTTON_NODES:
                raise ValueError('button_node_limit')
            _valid_ptr(node, 'button_node')
            if node in seen_nodes:
                raise ValueError('button_node_cycle')
            seen_nodes.add(node)
            node_raw = io.read(node, 24, slot, node, 24)
            following, prior, item = struct.unpack_from('<3Q', node_raw, 0)
            if prior != previous:
                raise ValueError('button_node_previous_mismatch')
            _valid_ptr(item, 'list_resource')
            if item in seen_resources:
                raise ValueError('duplicate_list_resource')
            seen_resources.add(item)
            entries.append((node, item, node + 16))
            raw_list_nodes.append((node, slot, following, prior, item))
            previous, slot, node = node, node, following
    if previous != last:
        raise ValueError('button_list_tail_mismatch')

    # Wave 1: verify resource vtables before reading deep fields (+0x100/+0xE0).
    expected_res_vt = module_base + RESOURCE_VTABLE_RVA
    vt_raws = _io_read_many(io, tuple(
        (item, 8, res_slot, item, 0x3b0)
        for _node_addr, item, res_slot in entries
    ))
    for vt_raw in vt_raws:
        if struct.unpack('<Q', vt_raw)[0] != expected_res_vt:
            raise ValueError('resource_vtable_mismatch')

    # Wave 2: read manager backlink (+0x100) and target flags (+0xE0) on verified resources.
    res_keys = []
    for _node_addr, item, res_slot in entries:
        res_keys.append((item + 0x100, 8, res_slot, item, 0x3b0))
        res_keys.append((item + 0xE0, 8, res_slot, item, 0x3b0))
    res_raws = _io_read_many(io, res_keys)

    resources: list[dict[str, Any]] = []
    res_tmasks: list[bool] = []
    observed_target_count = 0
    for idx, (node_addr, item, _res_slot) in enumerate(entries):
        res_mgr = struct.unpack('<Q', res_raws[idx * 2])[0]
        flags = struct.unpack('<Q', res_raws[idx * 2 + 1])[0]
        if res_mgr != manager:
            raise ValueError('list_resource_manager_mismatch')
        tmask = bool(flags & 0x08)
        res_tmasks.append(tmask)
        if tmask:
            observed_target_count += 1
        resources.append({
            'resource': hex(item),
            'node': hex(node_addr),
            'manager': hex(manager),
            'target_mask_set': tmask,
        })
    if observed_target_count != stored_target_count:
        raise ValueError('button_target_count_mismatch')

    try:
        bg_meta = getattr(io, '_button_group_meta', None)
        if not isinstance(bg_meta, dict):
            bg_meta = {}
            io._button_group_meta = bg_meta
        bg_meta[manager] = {
            'manager': manager,
            'manager_slot': manager_slot,
            'component': expected_component,
            'first': first,
            'last': last,
            'stored_target_count': stored_target_count,
            'list_nodes': tuple(raw_list_nodes),
            'list_node_tmasks': tuple(res_tmasks),
        }
    except Exception:
        pass

    return {'manager': hex(manager), 'component': hex(expected_component),
            'settled': True, 'resources': resources}


def _read_resource_chain_fast(io, module_base: int, resource: int, resource_slot: int, manager: int | None) -> dict[str, Any]:
    """Batched equivalent of RegisteredResourceChain.chain verifying each vtable before reading fields."""
    _valid_ptr(resource, 'resource')
    _valid_ptr(resource_slot, 'resource_slot')
    if manager is not None:
        _valid_ptr(manager, 'manager')

    session = getattr(io, 'session', None) or io
    if getattr(session, 'supports_chase', False) is True and callable(getattr(session, 'chase', None)):
        steps = (
            {
                'next_off': 0x3a8,
                'span': 0x3b0,
                'expected_vtable_rva': VT['resource'],
                'captures': ((0x100, 8),) if manager is not None else (),
            },
            {
                'next_off': 0x18,
                'span': 0x20,
                'expected_vtable_rva': VT['holder'],
            },
            {
                'next_off': 0x18,
                'span': 0x20,
                'expected_vtable_rva': VT['movie'],
            },
            {
                'next_off': 0x198,
                'span': 0x1a0,
                'expected_vtable_rva': VT['script_root'],
                'backlink_off': 0x10,
                'backlink_mode': 'prev_node',
            },
            {
                'next_off': 0x110,
                'span': 0x118,
                'expected_vtable_rva': _STAGE_VTABLE_RVA,
            },
            {
                'next_off': 0xFFFFFFFF,
                'span': 0xe8,
                'expected_vtable_rva': VT['container'],
                'backlink_off': 0x38,
                'backlink_mode': 'prev_node',
                'captures': ((0x6a, 4),),
            },
        )
        chase_spec = {
            'start_kind': 'heap',
            'start_addr': resource,
            'owner_slot': resource_slot,
            'expected_owner': resource,
            'span': 0x3b0,
            'max_hops': 6,
            'steps': steps,
        }
        call_fn = getattr(io, 'call', None)
        res = (
            call_fn('chase', [6], lambda: session.chase(chase_spec))
            if callable(call_fn)
            else session.chase(chase_spec)
        )
        hops = res.get('hops') or ()
        if res.get('stop_reason') != 'completed' or len(hops) != 6:
            raise ValueError('registered_ui_resource_chain_incomplete')
        if manager is not None:
            res_mgr = struct.unpack('<Q', hops[0]['captures'][0])[0]
            if res_mgr != manager:
                raise ValueError('registered_ui_resource_manager_mismatch')
        holder = _valid_ptr(number(hops[1]['addr']), 'holder')
        movie = _valid_ptr(number(hops[2]['addr']), 'movie')
        script_root = _valid_ptr(number(hops[3]['addr']), 'script_root')
        stage = _valid_ptr(number(hops[4]['addr']), 'stage')
        root = _valid_ptr(number(hops[5]['addr']), 'root')
        root_owner_slot = _valid_ptr(number(hops[5]['owner_slot']), 'root_owner_slot')
        return {
            'resource': hex(resource), 'resource_owner_slot': hex(resource_slot),
            'manager': hex(manager) if manager is not None else None,
            'holder': hex(holder), 'movie': hex(movie),
            'script_root': hex(script_root), 'stage': hex(stage), 'root': hex(root),
            'root_owner_slot': hex(root_owner_slot), 'source_scope': 'registered_ui_button_group_resource',
        }

    res_vt_raw = io.read(resource, 8, resource_slot, resource, 0x3b0)
    if struct.unpack('<Q', res_vt_raw)[0] != module_base + VT['resource']:
        raise ValueError('resource_vtable_unverified')
    if manager is not None:
        res_mgr_raw, holder_raw = _io_read_many(io, (
            (resource + 0x100, 8, resource_slot, resource, 0x3b0),
            (resource + 0x3a8, 8, resource_slot, resource, 0x3b0),
        ))
        if struct.unpack('<Q', res_mgr_raw)[0] != manager:
            raise ValueError('registered_ui_resource_manager_mismatch')
    else:
        holder_raw = io.read(resource + 0x3a8, 8, resource_slot, resource, 0x3b0)
    holder = _valid_ptr(struct.unpack('<Q', holder_raw)[0], 'holder')

    holder_vt_raw = io.read(holder, 8, resource + 0x3a8, holder, 0x20)
    if struct.unpack('<Q', holder_vt_raw)[0] != module_base + VT['holder']:
        raise ValueError('holder_vtable_unverified')
    movie_raw = io.read(holder + 0x18, 8, resource + 0x3a8, holder, 0x20)
    movie = _valid_ptr(struct.unpack('<Q', movie_raw)[0], 'movie')

    movie_vt_raw = io.read(movie, 8, holder + 0x18, movie, 0x20)
    if struct.unpack('<Q', movie_vt_raw)[0] != module_base + VT['movie']:
        raise ValueError('movie_vtable_unverified')
    script_raw = io.read(movie + 0x18, 8, holder + 0x18, movie, 0x20)
    script_root = _valid_ptr(struct.unpack('<Q', script_raw)[0], 'script_root')

    sr_vt_raw = io.read(script_root, 8, movie + 0x18, script_root, 0x1a0)
    if struct.unpack('<Q', sr_vt_raw)[0] != module_base + VT['script_root']:
        raise ValueError('script_root_vtable_unverified')
    sr_movie_raw, stage_raw = _io_read_many(io, (
        (script_root + 0x10, 8, movie + 0x18, script_root, 0x1a0),
        (script_root + 0x198, 8, movie + 0x18, script_root, 0x1a0),
    ))
    if struct.unpack('<Q', sr_movie_raw)[0] != movie:
        raise ValueError('registered_ui_script_movie_backlink_mismatch')
    stage = _valid_ptr(struct.unpack('<Q', stage_raw)[0], 'stage')

    stage_vt_raw = io.read(stage, 8, script_root + 0x198, stage, 0x118)
    if struct.unpack('<Q', stage_vt_raw)[0] != module_base + _STAGE_VTABLE_RVA:
        raise ValueError('registered_ui_stage_type_unknown')
    root_raw = io.read(stage + 0x110, 8, script_root + 0x198, stage, 0x118)
    root = _valid_ptr(struct.unpack('<Q', root_raw)[0], 'root')

    root_vt_raw = io.read(root, 8, stage + 0x110, root, 0xe8)
    if struct.unpack('<Q', root_vt_raw)[0] != module_base + VT['container']:
        raise ValueError('container_vtable_unverified')
    root_stage_raw, _root_flags_raw = _io_read_many(io, (
        (root + 0x38, 8, stage + 0x110, root, 0xe8),
        (root + 0x6a, 4, stage + 0x110, root, 0xe8),
    ))
    if struct.unpack('<Q', root_stage_raw)[0] != stage:
        raise ValueError('registered_ui_root_stage_backlink_mismatch')

    return {
        'resource': hex(resource), 'resource_owner_slot': hex(resource_slot),
        'manager': hex(manager) if manager is not None else None,
        'holder': hex(holder), 'movie': hex(movie),
        'script_root': hex(script_root), 'stage': hex(stage), 'root': hex(root),
        'root_owner_slot': hex(stage + 0x110), 'source_scope': 'registered_ui_button_group_resource',
    }


def _validate_cached_resource_holders(
    io,
    cache: UISessionCache | None,
    entries: list[tuple[int, int]] | tuple[tuple[int, int], ...],
    *,
    exclude_classes: frozenset[str] | set[str] | None = None,
    require_read_batch: bool = True,
) -> frozenset[int] | None:
    """Validate cached resource holders (+0x3a8) in one batched IPC before trusting cached classes.

    Returns the resource addresses whose live holder matched the cached holder, or
    ``None`` when the pre-check did not run (missing cache, or missing batch read
    capability when ``require_read_batch=True``). Resources with null, misaligned,
    missing, or changed holders are invalidated (clearing traits when any holder
    changed). On read errors, all queried entries are invalidated.
    """
    if cache is None:
        return None
    if require_read_batch:
        if (not callable(getattr(io, 'read_many', None))
                or getattr(getattr(io, 'session', None), 'supports_read_batch', False) is not True):
            return None
    elif not callable(getattr(io, 'read', None)) and not callable(getattr(io, 'read_many', None)):
        return None
    cached_entries = [
        (res, slot)
        for res, slot in entries
        if (cached_cls := cache.resource_classes.get(res)) is not None
        and (not exclude_classes or cached_cls not in exclude_classes)
    ]
    if not cached_entries:
        return frozenset()
    holder_keys = tuple(
        (res + 0x3a8, 8, slot, res, 0x3b0)
        for res, slot in cached_entries
    )
    try:
        holder_raws = _io_read_many(io, holder_keys)
    except UIReadAborted:
        raise
    except (PacketAnchorChanged, NativeReadError):
        for res, _slot in cached_entries:
            cache.invalidate_resource(res, clear_traits=False)
        raise
    except Exception:
        for res, _slot in cached_entries:
            cache.invalidate_resource(res, clear_traits=False)
        return frozenset()
    verified: set[int] = set()
    any_holder_changed = False
    for (res, _slot), raw in zip(cached_entries, holder_raws):
        observed_holder = struct.unpack('<Q', raw)[0]
        cached_holder = cache.resource_holders.get(res)
        if not observed_holder or (observed_holder & 7):
            cache.invalidate_resource(res, clear_traits=False)
            if cached_holder is not None:
                any_holder_changed = True
        elif cached_holder is None:
            cache.invalidate_resource(res, clear_traits=False)
        elif observed_holder != cached_holder:
            cache.invalidate_resource(res, clear_traits=False)
            any_holder_changed = True
        else:
            verified.add(res)
    if any_holder_changed:
        cache.invalidate_traits()
    return frozenset(verified)


def _validate_group_non_target_holders(
    io,
    cache: UISessionCache | None,
    rows: list[dict[str, Any]],
    target_classes: frozenset[str] | set[str],
    seen: set[int] | frozenset[int] = frozenset(),
) -> frozenset[int] | None:
    """Batch-validate cached non-target resource holders for one settled button-group."""
    if cache is None or not cache.resource_classes or not rows:
        return None
    if (not callable(getattr(io, 'read_many', None))
            or getattr(getattr(io, 'session', None), 'supports_read_batch', False) is not True):
        return None
    entries = [
        (res_id, number(row['node']) + 16)
        for row in rows
        if (res_id := number(row['resource'])) not in seen
    ]
    return _validate_cached_resource_holders(
        io, cache, entries, exclude_classes=target_classes, require_read_batch=True,
    )


def _finish_packet(session, *, discard_only: bool) -> dict | None:
    """Close an open packet cleanly, using discard() whenever the read aborted or failed."""
    if getattr(session, 'connection_failed', False) or getattr(session, 'closed', False):
        return None
    if hasattr(session, 'packet_id') and getattr(session, 'packet_id', None) is None:
        return None
    if discard_only:
        discard_fn = getattr(session, 'discard', None)
        end_retry_fn = getattr(session, 'end_retry', None)
        try:
            if callable(discard_fn):
                discard_fn()
            elif callable(end_retry_fn):
                end_retry_fn()
            else:
                session.end()
        except (PacketAnchorChanged, NativeReadError, RuntimeError, ValueError):
            pass
        return None
    try:
        end_retry_fn = getattr(session, 'end_retry', None)
        if callable(end_retry_fn):
            return end_retry_fn()
        return session.end()
    except PacketAnchorChanged:
        return None


def _sort_resources_for_class(
    rows: list[dict],
    cache: UISessionCache | None,
    target_cls: str,
) -> list[dict]:
    if cache is None or len(rows) <= 1:
        return rows
    def _rank(row: dict) -> int:
        cached = cache.get_resource_class(number(row['resource']))
        if cached == target_cls:
            return 0
        if cached is None:
            return 1
        return 2
    return sorted(rows, key=_rank)


def _sort_resources_for_classes(
    rows: list[dict],
    cache: UISessionCache | None,
    target_classes: frozenset[str],
) -> list[dict]:
    if cache is None or len(rows) <= 1:
        return rows

    def _rank(row: dict) -> int:
        cached = cache.get_resource_class(number(row['resource']))
        if cached in target_classes:
            return 0
        if cached is None:
            return 1
        return 2

    return sorted(rows, key=_rank)


def _resolve_game_arg(session, context: Any = None, game: dict | None = None) -> dict:
    """Accept either (session, game_or_context, ...) or (session, *, game=...) cleanly."""
    if game is not None:
        return game
    if isinstance(context, dict):
        if isinstance(context.get('game'), dict):
            return context['game']
        return context
    if context is not None and isinstance(getattr(context, 'game', None), dict):
        return context.game
    return session.game
