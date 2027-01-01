"""Typed read-only reader for Scaleform AS3 dynamic Objects (strings, scalars, nested dicts)."""
from __future__ import annotations

import math
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform.constants import scaleform_profile_for
from native.hubs.scaleform.focus_format import _clean_text_token
from native.hubs.scaleform.memory import (
    _AS3_USER_LIMIT,
    _io_read_many,
    _read_as3_string_nodes_batch,
    _resolve_slot_offset,
)
from native.hubs.scaleform.models import UIReadAborted, UISessionCache


_DATA_CONTEXT_KEYS = (
    'context',
    'label',
    'title',
    'name',
    'displayName',
    'header',
    'heading',
    'text',
    'tooltip',
    'subtitle',
    'subTitle',
    'tooltipDescription',
    'description',
)
_AS3_KIND_BOOL = 1
_AS3_KIND_INT32 = 2
_AS3_KIND_UINT32 = 3
_AS3_KIND_NUMBER = 4
_AS3_KIND_STRING_SET = (0x0a, 5)
_AS3_KIND_OBJECT = 0x0c


def _filter_fake_dict(
    raw_obj: Any,
    wanted_keys: tuple[str, ...] | None,
    raw_string_keys: frozenset[str],
    *,
    depth: int,
    max_depth: int,
) -> dict[str, Any]:
    if not isinstance(raw_obj, dict) or depth > max_depth:
        return {}
    out: dict[str, Any] = {}
    wanted = set(wanted_keys) if wanted_keys is not None else None
    for k, v in raw_obj.items():
        if not isinstance(k, str):
            continue
        if wanted is not None and k not in wanted:
            continue
        if isinstance(v, bool):
            out[k] = v
        elif isinstance(v, int):
            out[k] = v
        elif isinstance(v, float):
            if math.isfinite(v):
                out[k] = v
        elif isinstance(v, str):
            if k in raw_string_keys:
                stripped = v.strip()
                if stripped:
                    out[k] = stripped
            else:
                tok = _clean_text_token(v)
                if tok:
                    out[k] = tok
        elif isinstance(v, dict) and depth < max_depth:
            nested = _filter_fake_dict(
                v, None, raw_string_keys, depth=depth + 1, max_depth=max_depth,
            )
            if nested:
                out[k] = nested
    return out


def _read_dynamic_obj_at(
    io,
    module_base: int,
    obj_addr: int,
    obj_slot: int,
    *,
    wanted_keys: tuple[str, ...] | None,
    raw_string_keys: frozenset[str],
    depth: int,
    max_depth: int,
    max_entries: int,
) -> dict[str, Any]:
    if (
        depth > max_depth
        or not obj_addr
        or (obj_addr & 7)
        or not (0 < obj_addr < _AS3_USER_LIMIT)
    ):
        return {}
    profile = scaleform_profile_for(io)
    if profile is None:
        return {}
    obj_hdr = io.read(obj_addr, 0x38, obj_slot, obj_addr, 0x38)
    if len(obj_hdr) != 0x38:
        return {}
    if struct.unpack_from('<Q', obj_hdr, 0)[0] != module_base + profile.as3_dynamic_object_vtable_rva:
        return {}
    table = struct.unpack_from('<Q', obj_hdr, 0x30)[0]
    if not table or (table & 7) or table == module_base + profile.as3_empty_dynamic_table_rva:
        return {}
    thdr = io.read(table, 64, obj_addr + 0x30, table, 64)
    if len(thdr) != 64:
        return {}
    count = struct.unpack_from('<I', thdr, 8)[0]
    bitmap_end = struct.unpack_from('<Q', thdr, 16)[0]
    capacity = struct.unpack_from('<I', thdr, 24)[0]
    keys_ptr = struct.unpack_from('<Q', thdr, 32)[0]
    values_ptr = struct.unpack_from('<Q', thdr, 40)[0]
    if not (1 <= count <= capacity <= max_entries) or not keys_ptr or not values_ptr:
        return {}
    bitmap_size = ((capacity + 64) // 64) * 8
    if bitmap_end != table + 0x40 + bitmap_size:
        return {}
    bitmap_raw = io.read(table + 0x40, bitmap_size, obj_addr + 0x30, table, 0x40 + bitmap_size)
    bits = int.from_bytes(bitmap_raw, 'little')
    if bits >> capacity:
        return {}
    if (
        not (0 < keys_ptr < _AS3_USER_LIMIT) or (keys_ptr & 7)
        or not (0 < values_ptr < _AS3_USER_LIMIT) or (values_ptr & 7)
    ):
        return {}
    key_rows, val_rows = _io_read_many(io, (
        (keys_ptr, capacity * 16, table + 0x20, keys_ptr, capacity * 16),
        (values_ptr, capacity * 32, table + 0x28, values_ptr, capacity * 32),
    ))
    candidates: list[tuple[int, int, int, Any, int]] = []
    for entry in range(capacity):
        if not (bits & (1 << entry)):
            continue
        v_off = entry * 32
        v_flags = struct.unpack_from('<I', val_rows, v_off)[0]
        v_kind = v_flags & 0x1f
        if v_flags & 0x200:
            continue
        k_node = struct.unpack_from('<Q', key_rows, entry * 16 + 8)[0]
        if not k_node or (k_node & 7) or not (0 < k_node < _AS3_USER_LIMIT):
            continue
        k_slot = keys_ptr + entry * 16 + 8
        if v_kind == _AS3_KIND_BOOL:
            raw_b = val_rows[v_off + 16]
            if raw_b in (0, 1):
                candidates.append((k_node, k_slot, v_kind, raw_b == 1, 0))
        elif v_kind == _AS3_KIND_INT32:
            candidates.append((k_node, k_slot, v_kind, struct.unpack_from('<i', val_rows, v_off + 16)[0], 0))
        elif v_kind == _AS3_KIND_UINT32:
            candidates.append((k_node, k_slot, v_kind, struct.unpack_from('<I', val_rows, v_off + 16)[0], 0))
        elif v_kind == _AS3_KIND_NUMBER:
            fval = struct.unpack_from('<d', val_rows, v_off + 16)[0]
            if math.isfinite(fval):
                candidates.append((k_node, k_slot, v_kind, fval, 0))
        elif v_kind in _AS3_KIND_STRING_SET:
            v_node = struct.unpack_from('<Q', val_rows, v_off + 16)[0]
            if v_node and not (v_node & 7) and (0 < v_node < _AS3_USER_LIMIT):
                candidates.append((k_node, k_slot, v_kind, v_node, values_ptr + v_off + 16))
        elif v_kind == _AS3_KIND_OBJECT and depth < max_depth:
            nested_ptr = struct.unpack_from('<Q', val_rows, v_off + 16)[0]
            if nested_ptr and not (nested_ptr & 7) and (0 < nested_ptr < _AS3_USER_LIMIT):
                candidates.append((k_node, k_slot, v_kind, nested_ptr, values_ptr + v_off + 16))
    if not candidates:
        return {}

    k_strs = _read_as3_string_nodes_batch(io, [(kn, ks) for kn, ks, _vk, _v, _vs in candidates], max_bytes=64)
    wanted = set(wanted_keys) if wanted_keys is not None else None
    out: dict[str, Any] = {}
    str_to_read: list[tuple[str, int, int]] = []
    nested_to_read: list[tuple[str, int, int]] = []
    for (_kn, _ks, v_kind, val, v_slot), k_str in zip(candidates, k_strs):
        if not k_str or (wanted is not None and k_str not in wanted) or k_str in out:
            continue
        if v_kind in _AS3_KIND_STRING_SET:
            str_to_read.append((k_str, val, v_slot))
        elif v_kind == _AS3_KIND_OBJECT:
            nested_to_read.append((k_str, val, v_slot))
        else:
            out[k_str] = val

    if str_to_read:
        v_strs = _read_as3_string_nodes_batch(io, [(vn, vs) for _k, vn, vs in str_to_read], max_bytes=256)
        for (k_str, _vn, _vs), v_str in zip(str_to_read, v_strs):
            if not v_str:
                continue
            if k_str in raw_string_keys:
                stripped = v_str.strip()
                if stripped:
                    out[k_str] = stripped
            else:
                tok = _clean_text_token(v_str)
                if tok:
                    out[k_str] = tok

    for k_str, n_ptr, n_slot in nested_to_read:
        nested = _read_dynamic_obj_at(
            io, module_base, n_ptr, n_slot,
            wanted_keys=None, raw_string_keys=raw_string_keys,
            depth=depth + 1, max_depth=max_depth, max_entries=max_entries,
        )
        if nested:
            out[k_str] = nested
    return out


def read_as3_dynamic_object(
    graph: DiscoveryPacket,
    item: dict | None,
    field_name: str,
    wanted_keys: tuple[str, ...] | None = None,
    cache: UISessionCache | None = None,
    *,
    raw_string_keys: tuple[str, ...] = (),
    max_depth: int = 2,
    max_entries: int = 64,
    obj_ref: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Read typed properties (str, bool, int, uint, float, nested Object) from an AS3 Object slot."""
    if item is None:
        return {}
    raw_keys_set = frozenset(raw_string_keys)
    bounded_depth = max(0, min(2, int(max_depth)))
    bounded_entries = max(1, min(64, int(max_entries)))
    io = getattr(graph, 'io', None)
    if io is None or not hasattr(graph, 'ensure_catalog'):
        vals = item.get('values') if isinstance(item, dict) else None
        raw_obj = vals.get(field_name) if isinstance(vals, dict) else None
        return _filter_fake_dict(
            raw_obj, wanted_keys, raw_keys_set, depth=0, max_depth=bounded_depth,
        )

    module_base = getattr(graph, 'base', 0) or (cache.module_base if cache is not None else 0)
    if not module_base:
        return {}
    s = item['as3']
    obj_addr, obj_slot = obj_ref or (0, 0)
    for st_kind in () if obj_ref else ('value_inline', 'object_pointer', 'reference_wrapper'):
        off = _resolve_slot_offset(graph, item, field_name, st_kind, cache)
        if off is None:
            continue
        try:
            if st_kind == 'value_inline':
                raw = io.read(s + off, 32, item['owner_slot'], s, off + 32)
                flags = struct.unpack_from('<I', raw, 0)[0]
                if (flags & 0x1f) == _AS3_KIND_OBJECT and not (flags & 0x200):
                    obj_addr = struct.unpack_from('<Q', raw, 16)[0]
                    obj_slot = s + off + 16
            else:
                raw = io.read(s + off, 8, item['owner_slot'], s, off + 8)
                cand = struct.unpack('<Q', raw)[0] & ~3
                if cand:
                    obj_addr = cand
                    obj_slot = s + off
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            continue
        if obj_addr:
            break
    if not obj_addr or (obj_addr & 7) or not (0 < obj_addr < _AS3_USER_LIMIT):
        return {}
    try:
        return _read_dynamic_obj_at(
            io, module_base, obj_addr, obj_slot,
            wanted_keys=wanted_keys, raw_string_keys=raw_keys_set,
            depth=0, max_depth=bounded_depth, max_entries=bounded_entries,
        )
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return {}


def read_control_data_context(
    graph: DiscoveryPacket,
    item: dict | None,
    cache: UISessionCache | None = None,
) -> dict[str, str]:
    """Read standard label/tooltip/DataStore context keys from a control's _data or data Object."""
    if item is None:
        return {}
    for field_name in ('_data', 'data'):
        raw = read_as3_dynamic_object(
            graph, item, field_name, _DATA_CONTEXT_KEYS, cache,
            raw_string_keys=('context',), max_depth=0,
        )
        if raw:
            out: dict[str, str] = {}
            for k in _DATA_CONTEXT_KEYS:
                v = raw.get(k)
                if isinstance(v, str) and v.strip():
                    out[k] = v.strip() if k == 'context' else v
            if out:
                return out
    return {}
