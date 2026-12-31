"""Read-only Scaleform AS3 slot-offset, scalar, string, and reference RPM primitives."""
from __future__ import annotations

import math
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.batching import pack_read_batch_groups, resolve_batch_limits
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform.focus_format import _clean_text_token
from native.hubs.scaleform.labels import _short_class_name
from native.hubs.scaleform.constants import VT as _SF_VT
from native.hubs.scaleform.models import UIReadAborted, UISessionCache


def _valid_ptr(value: int, label: str) -> int:
    if type(value) is not int or not 0 < value < (1 << 47) or value & 7:
        raise ValueError('registered_ui_invalid_' + label)
    return value


def _io_read_many(io, keys):
    read_many = getattr(io, 'read_many', None)
    if callable(read_many):
        return read_many(keys)
    return tuple(io.read(*key) for key in keys)


def _read_many_chunked(io, keys) -> tuple[bytes, ...]:
    keys = tuple(keys)
    if not keys:
        return ()
    read_many = getattr(io, 'read_many', None)
    if len(keys) == 1 or not callable(read_many):
        return tuple(io.read(*key) for key in keys)
    sess = getattr(io, 'session', None)
    target = sess if (sess is not None and any(
        hasattr(sess, attr) for attr in (
            'effective_max_batch_bytes',
            'max_read_batch_bytes',
            'max_read_batch_items',
            'max_read_batch_line_chars',
        )
    )) else io
    max_items, max_bytes, max_chars = resolve_batch_limits(target)
    explicit = getattr(read_many, 'max_batch_bytes', None)
    if type(explicit) is int and explicit > 0:
        max_bytes = min(explicit, 262144)
    out: list[bytes] = []
    for group in pack_read_batch_groups(
        keys,
        max_items=max_items,
        max_batch_bytes=max_bytes,
        max_line_chars=max_chars,
    ):
        if len(group) == 1:
            out.append(io.read(*group[0]))
        else:
            out.extend(_io_read_many(io, group))
    return tuple(out)


def _resolve_item_root_and_holder(graph: Any, item: dict | None, cache: UISessionCache) -> tuple[int | None, int | None]:
    if not isinstance(item, dict):
        return None, None
    disp = item.get('display')
    root_map = getattr(cache, '_root_to_holder', None)
    if type(disp) is not int or disp <= 0 or not isinstance(root_map, dict):
        return None, None
    if disp in root_map:
        return disp, root_map[disp]
    g_nodes = getattr(graph, 'nodes', None)
    m_nodes = getattr(getattr(graph, 'menu', None), 'nodes', None)
    cur, seen = disp, set()
    for _ in range(64):
        if cur in root_map:
            return cur, root_map[cur]
        if cur in seen:
            break
        seen.add(cur)
        node = (g_nodes.get(cur) if isinstance(g_nodes, dict) else None) or (
            m_nodes.get(cur) if isinstance(m_nodes, dict) else None)
        if not isinstance(node, dict):
            break
        parent = node.get('parent')
        if type(parent) is int and parent > 0 and (
            parent in root_map
            or (isinstance(g_nodes, dict) and parent in g_nodes)
            or (isinstance(m_nodes, dict) and parent in m_nodes)
        ):
            cur = parent
        else:
            break
    return cur, root_map.get(cur)


def _bind_item_traits(graph: Any, item: dict | None, traits: int, cache: UISessionCache | None) -> None:
    if cache is None or not hasattr(cache, 'bind_trait_owner'):
        return
    root_addr, holder_addr = _resolve_item_root_and_holder(graph, item, cache)
    if holder_addr is not None or root_addr is not None:
        cache.bind_trait_owner(traits, holder_addr=holder_addr, root_addr=root_addr)


def _cached_class_name(graph: DiscoveryPacket, item: dict, cache: UISessionCache | None) -> str:
    traits = item['traits']
    if cache is not None:
        if traits in cache.class_names:
            _bind_item_traits(graph, item, traits, cache)
            return cache.class_names[traits]
        if traits in cache.unqualified_traits:
            _bind_item_traits(graph, item, traits, cache)
            raise ValueError('classname_traits_type_unverified')
    try:
        name = graph.class_name(item)
    except ValueError as exc:
        if cache is not None and type(exc) is ValueError and str(exc) == 'classname_traits_type_unverified':
            cache.unqualified_traits.add(traits)
            _bind_item_traits(graph, item, traits, cache)
        raise
    if cache is not None:
        cache.class_names[traits] = name
        _bind_item_traits(graph, item, traits, cache)
    return name


def _safe_short_class_name(
    graph: DiscoveryPacket,
    item: dict | None,
    cache: UISessionCache | None,
) -> str:
    """Resolve short AS3 class name fail-safely (built-in Flash Sprite/MovieClip traits raise ValueError)."""
    if item is None:
        return ''
    try:
        return _short_class_name(_cached_class_name(graph, item, cache))
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return ''


_DATA_SLOT_STORAGES = frozenset({
    'boolean', 'int32', 'uint32', 'number', 'string_node',
    'reference_wrapper', 'object_pointer', 'value_inline',
})


def _bulk_cache_catalog(
    traits: int,
    cat: dict,
    cache: UISessionCache,
    *,
    holder_addr: int | None = None,
    root_addr: int | None = None,
) -> None:
    """Bulk-populate all data-slot offsets from a traits catalog into UISessionCache."""
    seen_pairs: set[tuple[str, str]] = set()
    for cont in cat.get('containers', ()):
        for slot in cont.get('slots', ()):
            sname = slot.get('name')
            storage = slot.get('storage')
            off = slot.get('offset_or_index')
            if not sname or storage not in _DATA_SLOT_STORAGES or type(off) is not int or not (0 <= off <= 65528):
                continue
            pair = (sname, storage)
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                cache.field_offsets[(traits, sname, storage)] = off
    cache.cataloged_traits.add(traits)
    if (holder_addr is not None or root_addr is not None) and hasattr(cache, 'bind_trait_owner'):
        cache.bind_trait_owner(traits, holder_addr=holder_addr, root_addr=root_addr)


def _resolve_slot_offset(
    graph: DiscoveryPacket,
    item: dict,
    name: str,
    kind: str,
    cache: UISessionCache | None,
) -> int | None:
    """Resolve an AS3 data-slot byte offset, bulk-caching all data slots on first traits lookup."""
    traits = item['traits']
    key = (traits, name, kind)
    if cache is not None:
        if key in cache.field_offsets:
            _bind_item_traits(graph, item, traits, cache)
            return cache.field_offsets[key]
        if traits in cache.cataloged_traits:
            _bind_item_traits(graph, item, traits, cache)
            return None
    if not hasattr(graph, 'ensure_catalog'):
        return None
    try:
        cat = graph.ensure_catalog(traits, item['as3'])
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None
    if cache is not None:
        root_addr, holder_addr = _resolve_item_root_and_holder(graph, item, cache)
        _bulk_cache_catalog(traits, cat, cache, holder_addr=holder_addr, root_addr=root_addr)
        return cache.field_offsets.get(key)
    for cont in cat.get('containers', ()):
        for slot in cont.get('slots', ()):
            if slot.get('name') == name and slot.get('storage') == kind:
                off = slot.get('offset_or_index')
                if type(off) is int and 0 <= off <= 65528:
                    return off
                return None
    return None


def _read_field_fast(graph: DiscoveryPacket, item: dict, name: str, kind: str,
                     cache: UISessionCache | None) -> Any:
    """Read a typed AS3 primitive field, reusing bulk-cached slot offsets for this session."""
    io = getattr(graph, 'io', None)
    if io is not None and hasattr(graph, 'ensure_catalog'):
        off = _resolve_slot_offset(graph, item, name, kind, cache)
        if off is None:
            return None
        try:
            if kind == 'boolean':
                raw = io.read(item['as3'] + off, 1, item['owner_slot'], item['as3'], off + 1)
                if raw[0] not in (0, 1):
                    return None
                return raw[0] == 1
            if kind == 'int32':
                raw = io.read(item['as3'] + off, 4, item['owner_slot'], item['as3'], off + 4)
                return struct.unpack('<i', raw)[0]
            if kind == 'uint32':
                raw = io.read(item['as3'] + off, 4, item['owner_slot'], item['as3'], off + 4)
                return struct.unpack('<I', raw)[0]
            if kind == 'number':
                raw = io.read(item['as3'] + off, 8, item['owner_slot'], item['as3'], off + 8)
                val = struct.unpack('<d', raw)[0]
                return val if math.isfinite(val) else None
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return None

    try:
        return graph.value(item, name, kind)
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None


_FIELD_KIND_SIZES: dict[str, int] = {
    'boolean': 1,
    'int32': 4,
    'uint32': 4,
    'number': 8,
}


def _decode_scalar_field(kind: str, raw: bytes) -> Any:
    if kind == 'boolean':
        return (raw[0] == 1) if raw[0] in (0, 1) else None
    if kind == 'int32':
        return struct.unpack('<i', raw)[0]
    if kind == 'uint32':
        return struct.unpack('<I', raw)[0]
    if kind == 'number':
        val = struct.unpack('<d', raw)[0]
        return val if math.isfinite(val) else None
    return None


def _read_fields_fast(
    graph: DiscoveryPacket,
    item: dict,
    specs: tuple[tuple[str, str], ...],
    cache: UISessionCache | None,
) -> dict[str, Any]:
    """Read multiple primitive AS3 fields on one object in a single batched IPC."""
    io = getattr(graph, 'io', None)
    if (io is None
            or not hasattr(graph, 'ensure_catalog')
            or not callable(getattr(io, 'read_many', None))):
        return {name: _read_field_fast(graph, item, name, kind, cache) for name, kind in specs}
    results: dict[str, Any] = {name: None for name, _kind in specs}
    to_read: list[tuple[str, str, tuple[int, int, int, int, int]]] = []
    as3 = item['as3']
    owner_slot = item['owner_slot']
    for name, kind in specs:
        size = _FIELD_KIND_SIZES.get(kind)
        if size is None:
            continue
        off = _resolve_slot_offset(graph, item, name, kind, cache)
        if off is not None:
            to_read.append((name, kind, (as3 + off, size, owner_slot, as3, off + size)))
    if not to_read:
        return results
    try:
        raws = _io_read_many(io, tuple(entry[2] for entry in to_read))
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return {name: _read_field_fast(graph, item, name, kind, cache) for name, kind in specs}
    for (name, kind, _key), raw in zip(to_read, raws):
        try:
            results[name] = _decode_scalar_field(kind, raw)
        except Exception:
            results[name] = None
    return results


def _read_reference_fast(
    graph: DiscoveryPacket,
    item: dict,
    field_name: str,
    cache: UISessionCache | None,
    *,
    text: bool = False,
) -> dict | None:
    """Read a DisplayObject/TextField AS3 reference using bulk-cached reference_wrapper offsets."""
    io = getattr(graph, 'io', None)
    if io is not None and hasattr(graph, 'instance') and hasattr(graph, 'ensure_catalog'):
        off = _resolve_slot_offset(graph, item, field_name, 'reference_wrapper', cache)
        if off is None:
            return None
        try:
            s = item['as3']
            raw = io.read(s + off, 8, item['owner_slot'], s, off + 8)
            child = struct.unpack('<Q', raw)[0]
            if not child or child & 3:
                return None
            return graph.instance(child, s + off, text=text)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return None

    try:
        if text:
            return graph.reference(item, field_name, text=True)
        return graph.reference(item, field_name)
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except TypeError:
        try:
            return graph.reference(item, field_name)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return None
    except Exception:
        return None


def _read_references_fast(
    graph: DiscoveryPacket,
    item: dict,
    field_names: tuple[str | tuple[str, bool], ...] | list[str | tuple[str, bool]],
    cache: UISessionCache | None,
    *,
    text: bool = False,
) -> dict[str, dict | None]:
    """Read multiple DisplayObject/TextField AS3 reference pointers in one batched IPC."""
    norm_specs = [(s[0], bool(s[1])) if isinstance(s, tuple) else (s, text) for s in field_names]
    if not norm_specs:
        return {}
    io = getattr(graph, 'io', None)
    if (io is None or not hasattr(graph, 'instance') or not hasattr(graph, 'ensure_catalog')
            or len(norm_specs) <= 1 or not callable(getattr(io, 'read_many', None))):
        return {n: _read_reference_fast(graph, item, n, cache, text=t) for n, t in norm_specs}
    results: dict[str, dict | None] = {n: None for n, _t in norm_specs}
    s, owner_slot = item['as3'], item['owner_slot']
    to_read = [
        (n, t, off, (s + off, 8, owner_slot, s, off + 8))
        for n, t in norm_specs
        if (off := _resolve_slot_offset(graph, item, n, 'reference_wrapper', cache)) is not None
    ]
    if not to_read:
        return results
    try:
        raws = _read_many_chunked(io, tuple(e[3] for e in to_read))
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return {n: _read_reference_fast(graph, item, n, cache, text=t) for n, t in norm_specs}
    for (name, is_text, off, _key), raw in zip(to_read, raws):
        try:
            if len(raw) == 8 and (child := struct.unpack('<Q', raw)[0]) and not (child & 3):
                results[name] = graph.instance(child, s + off, text=is_text)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            results[name] = None
    return results


_CONTAINER_VTABLE_RVA = _SF_VT['container']
_MOVIECLIP_BRIDGE_VTABLE_RVA = _SF_VT['movieclip_bridge']
_AS3_DISPLAY_INSTANCE_VTABLES = (0x04ec3fe0, 0x04ec3e78)


def _from_displays_batch(graph: DiscoveryPacket, items) -> list[dict | None]:
    """Resolve multiple display containers to AS3 instances in batched read waves."""
    parsed = [
        (e.get('address', 0), e.get('owner_slot', 0)) if isinstance(e, dict) else (e[0], e[1])
        for e in items
    ]
    if not parsed:
        return []

    def _safe_one(addr: int, slot: int) -> dict | None:
        if not addr or (addr & 7) or not slot:
            return None
        try:
            return graph.from_display(addr, slot)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return None

    io, base, nodes = getattr(graph, 'io', None), getattr(graph, 'base', None), getattr(graph, 'nodes', None)
    if (io is None or not callable(getattr(io, 'read_many', None))
            or type(base) is not int or not isinstance(nodes, dict) or len(parsed) <= 1):
        return [_safe_one(addr, slot) for addr, slot in parsed]

    out: list[dict | None] = [None] * len(parsed)
    active = [
        (idx, addr, slot) for idx, (addr, slot) in enumerate(parsed)
        if type(addr) is int and addr > 0 and not (addr & 7) and type(slot) is int and slot > 0
    ]
    if not active:
        return out
    try:
        vt_raws = _read_many_chunked(io, tuple((addr, 8, slot, addr, 0xe8) for _i, addr, slot in active))
        w2_items = [
            (idx, addr, slot) for (idx, addr, slot), vt_raw in zip(active, vt_raws)
            if len(vt_raw) == 8 and struct.unpack('<Q', vt_raw)[0] - base == _CONTAINER_VTABLE_RVA
        ]
        if not w2_items:
            return out
        w2_raws = _read_many_chunked(io, tuple(
            k for _i, addr, slot in w2_items for k in ((addr + 0x38, 8, slot, addr, 0xe8), (addr + 0x6a, 4, slot, addr, 0xe8))
        ))
        w3_items: list[tuple[int, int, int, dict]] = []
        for pos, (idx, addr, slot) in enumerate(w2_items):
            par_raw, flags = w2_raws[pos * 2], w2_raws[pos * 2 + 1]
            if len(par_raw) != 8 or len(flags) != 4 or not flags[3]:
                continue
            node = {
                'address': addr, 'owner_slot': slot, 'vtable_rva': _CONTAINER_VTABLE_RVA,
                'parent': struct.unpack('<Q', par_raw)[0],
                'own_visible': bool(int.from_bytes(flags[:2], 'little') & 0x4000),
                'bridge_index': flags[3], 'kind': 'container',
            }
            old = nodes.get(addr)
            if old is not None and any(old[k] != node[k] for k in ('vtable_rva', 'parent', 'own_visible', 'bridge_index')):
                continue
            w3_items.append((idx, addr, slot, node))
        if not w3_items:
            return out
        w3_raws = _read_many_chunked(io, tuple(
            (addr + node['bridge_index'] * 4, 32, slot, addr, 0x500) for _i, addr, slot, node in w3_items
        ))
        expected_bridge = base + _MOVIECLIP_BRIDGE_VTABLE_RVA
        w4_items: list[tuple[int, int, dict, int, int]] = []
        for (idx, addr, _slot, node), braw in zip(w3_items, w3_raws):
            if len(braw) != 32:
                continue
            iface = addr + node['bridge_index'] * 4
            s_strong, s_weak = struct.unpack_from('<Q', braw, 16)[0], struct.unpack_from('<Q', braw, 8)[0]
            s = s_strong or s_weak
            if struct.unpack_from('<Q', braw, 0)[0] != expected_bridge or struct.unpack_from('<Q', braw, 24)[0] != addr or not s or (s & 7):
                continue
            w4_items.append((idx, addr, node, s, iface + (16 if s_strong else 8)))
        if not w4_items:
            return out
        w4_raws = _read_many_chunked(io, tuple((s, 8, as3_slot, s, 0x90) for _i, _a, _n, s, as3_slot in w4_items))
        w5_items = [
            (idx, addr, node, s, as3_slot, inst_vt)
            for (idx, addr, node, s, as3_slot), ivt_raw in zip(w4_items, w4_raws)
            if len(ivt_raw) == 8 and (inst_vt := struct.unpack('<Q', ivt_raw)[0] - base) in _AS3_DISPLAY_INSTANCE_VTABLES
        ]
        if not w5_items:
            return out
        w5_raws = _read_many_chunked(io, tuple(
            k for _i, _a, _n, s, as3_slot, _ivt in w5_items for k in ((s + 0x28, 8, as3_slot, s, 0x90), (s + 0x88, 8, as3_slot, s, 0x90))
        ))
        instances = getattr(graph, 'instances', None)
        for pos, (idx, addr, node, s, as3_slot, inst_vt) in enumerate(w5_items):
            tr_raw, d_raw = w5_raws[pos * 2], w5_raws[pos * 2 + 1]
            if len(tr_raw) != 8 or len(d_raw) != 8:
                continue
            traits, disp = struct.unpack('<Q', tr_raw)[0], struct.unpack('<Q', d_raw)[0]
            if not traits or (traits & 7) or disp != addr:
                continue
            if addr not in nodes:
                nodes[addr] = node
            res_item = {
                'as3': s, 'owner_slot': as3_slot, 'traits': traits, 'display': disp,
                'instance_vtable_rva': inst_vt, 'own_visible': node['own_visible'],
            }
            if isinstance(instances, dict):
                instances[s] = res_item
            out[idx] = res_item
        return out
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return [_safe_one(addr, slot) for addr, slot in parsed]


def _display_node_with_name(
    graph: DiscoveryPacket,
    disp_addr: int,
    *,
    path: list[int],
) -> dict:
    """Return a walk-ready display node copy guaranteed to populate 'name'."""
    base_node = graph.nodes[disp_addr]
    if 'name' not in base_node:
        menu = getattr(graph, 'menu', None)
        menu_nodes = getattr(menu, 'nodes', None)
        if isinstance(menu_nodes, dict) and disp_addr in menu_nodes and 'name' in menu_nodes[disp_addr]:
            base_node['name'] = menu_nodes[disp_addr]['name']
        else:
            resolved_name: str | None = None
            io = getattr(graph, 'io', None)
            if io is not None and menu is not None and hasattr(menu, 'string'):
                try:
                    extra = struct.unpack(
                        '<Q', io.read(disp_addr + 0x70, 8, base_node['owner_slot'], disp_addr, 0xe8),
                    )[0]
                    if extra and not (extra & 7):
                        name_node = struct.unpack(
                            '<Q', io.read(extra + 0x10, 8, disp_addr + 0x70, extra, 0x18),
                        )[0]
                        resolved_name = menu.string(name_node, extra + 0x10)
                except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                    raise
                except Exception:
                    resolved_name = None
            base_node['name'] = resolved_name
    return {**base_node, 'path': path}


_AS3_USER_LIMIT = 1 << 47
_AS3_DYNAMIC_OBJECT_VTABLE_RVA = 0x04ea6df0
_AS3_EMPTY_DYNAMIC_TABLE_RVA = 0x05f2cfb0
_AS3_ARRAY_VTABLE_RVA = 0x04ea7c80


def _read_as3_string_node(io, node_ptr: int, owner_slot: int, *, max_bytes: int = 256) -> str | None:
    """Read one Scaleform ASStringNode (40-byte header: +0x00 chars*, +0x20 size)."""
    if not node_ptr or node_ptr & 7 or not (0 < node_ptr < _AS3_USER_LIMIT):
        return None
    try:
        return _read_as3_string_nodes_batch(io, [(node_ptr, owner_slot)], max_bytes=max_bytes)[0]
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None


def _read_as3_string_nodes_batch(
    io,
    specs: list[tuple[int, int]],
    *,
    max_bytes: int,
) -> list[str | None]:
    """Batch-read Scaleform ASStringNode headers and UTF-8 payloads for (node_ptr, owner_slot) pairs."""
    if not specs:
        return []
    out: list[str | None] = [None] * len(specs)
    hdrs = _read_many_chunked(io, tuple((n, 40, slot, n, 40) for n, slot in specs))
    pay_items: list[tuple[int, int]] = []
    pay_keys: list[tuple[int, int, int, int, int]] = []
    for idx, ((n, _slot), hdr) in enumerate(zip(specs, hdrs)):
        if len(hdr) != 40:
            continue
        chars_ptr, size = struct.unpack_from('<Q', hdr, 0)[0], struct.unpack_from('<I', hdr, 32)[0]
        if 0 < size <= max_bytes and 0 < chars_ptr < _AS3_USER_LIMIT:
            pay_items.append((idx, size))
            pay_keys.append((chars_ptr, size, n, chars_ptr, size))
    if pay_keys:
        raws = _read_many_chunked(io, tuple(pay_keys))
        for (idx, size), raw in zip(pay_items, raws):
            if len(raw) == size:
                try:
                    out[idx] = raw.decode('utf-8', errors='strict')
                except Exception:
                    pass
    return out


def _read_dynamic_object_strings(
    graph: DiscoveryPacket,
    item: dict | None,
    field_name: str,
    wanted_keys: tuple[str, ...],
    cache: UISessionCache | None,
    *, scalars: bool = False, objects: bool = False, raw_text: bool = False, obj_ref: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Read named string (or, with ``scalars``, bool and int) properties from an AS3 Object slot such as Button._data.

    ``objects`` returns the address and slot of nested Objects, to be passed on as ``obj_ref``. ``raw_text``
    leaves the game's text tokens as they are.
    """
    if item is None or not wanted_keys:
        return {}
    wanted = set(wanted_keys)
    io = getattr(graph, 'io', None)
    if io is None or not hasattr(graph, 'ensure_catalog'):
        vals = item.get('values') if isinstance(item, dict) else None
        raw_obj = vals.get(field_name) if isinstance(vals, dict) else None
        if isinstance(raw_obj, dict):
            out: dict[str, Any] = {}
            for k in wanted_keys:
                v = raw_obj.get(k)
                if scalars and isinstance(v, (bool, int)) or objects and isinstance(v, dict):
                    out[k] = v
                elif not scalars and not objects and isinstance(v, str):
                    tok = _clean_text_token(v)
                    if tok:
                        out[k] = tok
            return out
        return {}

    module_base = getattr(graph, 'base', 0) or (cache.module_base if cache is not None else 0)
    if not module_base:
        return {}
    s = item['as3']
    obj_addr, obj_slot = obj_ref or (0, 0)  # obj_ref reads an Object found elsewhere, such as in an Array.
    for st_kind in () if obj_ref else ('value_inline', 'object_pointer', 'reference_wrapper'):
        off = _resolve_slot_offset(graph, item, field_name, st_kind, cache)
        if off is None:
            continue
        try:
            if st_kind == 'value_inline':
                raw = io.read(s + off, 32, item['owner_slot'], s, off + 32)
                flags = struct.unpack_from('<I', raw, 0)[0]
                if (flags & 0x1f) == 0x0c and not (flags & 0x200):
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
    if not obj_addr or obj_addr & 7 or not (0 < obj_addr < _AS3_USER_LIMIT):
        return {}

    try:
        obj_hdr = io.read(obj_addr, 0x38, obj_slot, obj_addr, 0x38)
        if struct.unpack_from('<Q', obj_hdr, 0)[0] != module_base + _AS3_DYNAMIC_OBJECT_VTABLE_RVA:
            return {}
        table = struct.unpack_from('<Q', obj_hdr, 0x30)[0]
        if not table or table & 7 or table == module_base + _AS3_EMPTY_DYNAMIC_TABLE_RVA:
            return {}
        thdr = io.read(table, 64, obj_addr + 0x30, table, 64)
        count = struct.unpack_from('<I', thdr, 8)[0]
        bitmap_end = struct.unpack_from('<Q', thdr, 16)[0]
        capacity = struct.unpack_from('<I', thdr, 24)[0]
        keys_ptr = struct.unpack_from('<Q', thdr, 32)[0]
        values_ptr = struct.unpack_from('<Q', thdr, 40)[0]
        if not (1 <= count <= capacity <= 64) or not keys_ptr or not values_ptr:
            return {}
        bitmap_size = ((capacity + 64) // 64) * 8
        if bitmap_end != table + 0x40 + bitmap_size:
            return {}
        bitmap_raw = io.read(table + 0x40, bitmap_size, obj_addr + 0x30, table, 0x40 + bitmap_size)
        bits = int.from_bytes(bitmap_raw, 'little')
        if bits >> capacity:
            return {}
        if not (0 < keys_ptr < _AS3_USER_LIMIT) or (keys_ptr & 7) or not (0 < values_ptr < _AS3_USER_LIMIT) or (values_ptr & 7):
            return {}
        key_rows, val_rows = _io_read_many(io, (
            (keys_ptr, capacity * 16, table + 0x20, keys_ptr, capacity * 16),
            (values_ptr, capacity * 32, table + 0x28, values_ptr, capacity * 32),
        ))
        # Pre-filter occupied bucket entries on value kind/weak flags BEFORE reading any ASStringNode.
        candidates: list[tuple[int, int, int, int]] = []
        for entry in range(capacity):
            if not (bits & (1 << entry)):
                continue
            v_off = entry * 32
            v_flags = struct.unpack_from('<I', val_rows, v_off)[0]
            v_kind = v_flags & 0x1f
            if v_kind not in ((1, 2, 3) if scalars else (0x0c,) if objects else (0x0a, 5)) or (v_flags & 0x200):
                continue
            k_node = struct.unpack_from('<Q', key_rows, entry * 16 + 8)[0]
            v_node = struct.unpack_from('<Q', val_rows, v_off + 16)[0]
            if scalars:  # Boolean fills the low byte and int the low 4 bytes. The rest is stale.
                if k_node and not k_node & 7 and k_node < _AS3_USER_LIMIT and (v_kind != 1 or v_node & 0xff in (0, 1)):
                    value = bool(v_node & 1) if v_kind == 1 else struct.unpack_from('<i' if v_kind == 2 else '<I', val_rows, v_off + 16)[0]
                    candidates.append((k_node, keys_ptr + entry * 16 + 8, value, 0))
                continue
            if (not k_node or (k_node & 7) or not (0 < k_node < _AS3_USER_LIMIT)
                    or not v_node or (v_node & 7) or not (0 < v_node < _AS3_USER_LIMIT)):
                continue
            candidates.append((k_node, keys_ptr + entry * 16 + 8, v_node, values_ptr + v_off + 16))
        if not candidates:
            return {}

        k_strs = _read_as3_string_nodes_batch(io, [(kn, ks) for kn, ks, _vn, _vs in candidates], max_bytes=64)
        if scalars:
            return {k: c[2] for c, k in zip(candidates, k_strs) if k in wanted}
        matched: list[tuple[str, int, int]] = []
        seen_matched: set[str] = set()
        for (_kn, _ks, v_node, v_slot), k_str in zip(candidates, k_strs):
            if k_str in wanted and k_str not in seen_matched:
                seen_matched.add(k_str)
                matched.append((k_str, v_node, v_slot))
                if len(matched) == len(wanted):
                    break
        if not matched:
            return {}
        if objects:
            return {k: (v_node, v_slot) for k, v_node, v_slot in matched}
        v_strs = _read_as3_string_nodes_batch(io, [(vn, vs) for _k, vn, vs in matched], max_bytes=256)
        out: dict[str, str] = {}
        for (k_str, _vn, _vs), v_str in zip(matched, v_strs):
            tok = (v_str if raw_text else _clean_text_token(v_str)) if v_str else None
            if tok:
                out[k_str] = tok
        return out
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return {}


def _read_string_field_fast(
    graph: DiscoveryPacket,
    item: dict,
    name: str,
    cache: UISessionCache | None,
    *,
    max_bytes: int = 256,
) -> str | None:
    """Read an AS3 string_node slot using bulk-cached slot offsets."""
    io = getattr(graph, 'io', None)
    if io is None or not hasattr(graph, 'ensure_catalog'):
        try:
            val = graph.value(item, name, 'string_node')
            return val if isinstance(val, str) and val.strip() else None
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return None
    off = _resolve_slot_offset(graph, item, name, 'string_node', cache)
    if off is None:
        return None
    try:
        raw_ptr = io.read(item['as3'] + off, 8, item['owner_slot'], item['as3'], off + 8)
        node_ptr = struct.unpack('<Q', raw_ptr)[0]
        if not node_ptr:
            return None
        header = io.read(node_ptr, 40, item['as3'] + off, node_ptr, 40)
        str_ptr = struct.unpack_from('<Q', header, 0)[0]
        size = struct.unpack_from('<I', header, 32)[0]
        if size == 0 or size > max_bytes or not str_ptr:
            return None
        text = io.read(str_ptr, size, node_ptr, str_ptr, size).decode('utf-8', errors='strict')
        return text if text.strip() else None
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None


def _read_number_field(graph: DiscoveryPacket, item: dict, name: str,
                       cache: UISessionCache | None) -> float | None:
    """Read an AS3 IEEE-754 double slot ('number') using bulk-cached slot offsets."""
    val = _read_field_fast(graph, item, name, 'number', cache)
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
        return float(val)
    return None


def _read_plain_ref_ptr(
    graph: DiscoveryPacket,
    as3_ptr: int,
    owner_slot: int,
    traits: int,
    field_name: str,
    cache: UISessionCache | None,
    *,
    storage_kinds: tuple[str, ...] = ('reference_wrapper',),
) -> tuple[int, int] | None:
    """Read a reference pointer (without requiring a DisplayObject) and return (ptr, slot_addr)."""
    io = getattr(graph, 'io', None)
    if io is None:
        return None
    off: int | None = None
    dummy = {'as3': as3_ptr, 'owner_slot': owner_slot, 'traits': traits}
    for kind in storage_kinds:
        off = _resolve_slot_offset(graph, dummy, field_name, kind, cache)
        if off is not None:
            break
    if off is None:
        return None
    try:
        raw = io.read(as3_ptr + off, 8, owner_slot, as3_ptr, off + 8)
        ptr = struct.unpack('<Q', raw)[0] & ~3
        return (ptr, as3_ptr + off) if ptr else None
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None
