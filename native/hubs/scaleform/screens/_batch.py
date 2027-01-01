"""Shared batched AS3 string-slot and reference-text helpers for Scaleform focus/screen readers."""
from __future__ import annotations

import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.hubs.scaleform.menu_packet import MenuPacket
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform.dom import (
    _clean_hud_text,
    _collect_named_texts,
    _display_node_for_ref,
    _read_node_first_text,
    _read_ref_or_child_node,
    _read_ref_or_child_text,
    _safe_from_display,
)
from native.hubs.scaleform.constants import scaleform_profile_for
from native.hubs.scaleform.labels import _short_class_name
from native.hubs.scaleform.memory import (
    _cached_class_name,
    _display_node_with_name,
    _from_displays_batch,
    _read_as3_string_nodes_batch,
    _read_many_chunked,
    _read_references_fast,
    _read_string_field_fast,
    _resolve_slot_offset,
)
from native.hubs.scaleform.models import UIReadAborted, UISessionCache


_AS3_USER_LIMIT = 1 << 47


def _read_string_fields_fast(
    graph: DiscoveryPacket,
    item: dict | None,
    field_names: tuple[str, ...] | list[str],
    cache: UISessionCache | None,
    *,
    max_bytes: int = 256,
) -> dict[str, str | None]:
    """Read multiple AS3 string_node slots on one object in batched IPC waves."""
    names = tuple(field_names)
    if not names:
        return {}
    if item is None:
        return {n: None for n in names}
    io = getattr(graph, 'io', None)
    if (io is None
            or not hasattr(graph, 'ensure_catalog')
            or len(names) <= 1
            or not callable(getattr(io, 'read_many', None))):
        return {n: _read_string_field_fast(graph, item, n, cache, max_bytes=max_bytes) for n in names}

    results: dict[str, str | None] = {n: None for n in names}
    s, owner_slot = item['as3'], item['owner_slot']
    to_read: list[tuple[str, int, tuple[int, int, int, int, int]]] = []
    for name in names:
        off = _resolve_slot_offset(graph, item, name, 'string_node', cache)
        if off is not None:
            to_read.append((name, off, (s + off, 8, owner_slot, s, off + 8)))
    if not to_read:
        return results

    try:
        ptr_raws = _read_many_chunked(io, tuple(e[2] for e in to_read))
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return {n: _read_string_field_fast(graph, item, n, cache, max_bytes=max_bytes) for n in names}

    node_specs: list[tuple[str, int, int]] = []
    for (name, off, _key), raw in zip(to_read, ptr_raws):
        if len(raw) != 8:
            continue
        node_ptr = struct.unpack('<Q', raw)[0]
        if node_ptr and not (node_ptr & 7) and 0 < node_ptr < _AS3_USER_LIMIT:
            node_specs.append((name, node_ptr, s + off))
    if not node_specs:
        return results

    try:
        strs = _read_as3_string_nodes_batch(
            io,
            [(ptr, slot) for _n, ptr, slot in node_specs],
            max_bytes=max_bytes,
        )
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return {n: _read_string_field_fast(graph, item, n, cache, max_bytes=max_bytes) for n in names}

    for (name, _ptr, _slot), txt in zip(node_specs, strs):
        if isinstance(txt, str) and txt.strip():
            results[name] = txt
    return results


def _find_visible_children_map(
    graph: DiscoveryPacket,
    parent_node: dict | None,
    target_names: tuple[str, ...] | list[str],
    *,
    max_depth: int = 3,
    max_nodes: int = 48,
    case_insensitive: bool = False,
) -> dict[str, dict]:
    """Single-BFS lookup matching multiple visible child container/text names under parent_node."""
    if parent_node is None or not target_names:
        return {}
    key_to_orig: dict[str, list[str]] = {}
    for name in target_names:
        k = name.lower() if case_insensitive else name
        key_to_orig.setdefault(k, []).append(name)
    found: dict[str, dict] = {}
    wanted_keys = set(key_to_orig)
    queue: list[tuple[dict, int]] = [(parent_node, 0)]
    seen: set[int] = set()
    while queue and len(seen) < max_nodes and wanted_keys:
        cur, depth = queue.pop(0)
        addr = cur['address']
        if addr in seen or cur.get('own_visible') is False:
            continue
        seen.add(addr)
        cname = cur.get('name') or ''
        if addr != parent_node['address']:
            key = cname.lower() if case_insensitive else cname
            if key in wanted_keys:
                for orig in key_to_orig[key]:
                    found[orig] = cur
                wanted_keys.discard(key)
                if not wanted_keys:
                    break
        if depth < max_depth and cur.get('kind') == 'container':
            try:
                for ch in graph.menu.children(cur)[:24]:
                    if ch['address'] not in seen:
                        queue.append((ch, depth + 1))
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                pass
    return found


def _extract_text_from_ref(graph: DiscoveryPacket, ref: dict) -> tuple[bool, str | None]:
    """Extract cleaned text from an already-resolved TextField or Label AS3 reference."""
    if ref.get('own_visible') is False:
        return True, None
    if isinstance(ref.get('text'), str) and ref['text'].strip():
        return True, _clean_hud_text(ref['text'])
    node = _display_node_for_ref(graph, ref)
    if node is None:
        disp = ref.get('display')
        nodes = getattr(graph, 'nodes', None)
        if disp and isinstance(nodes, dict) and disp in nodes and nodes[disp].get('own_visible') is False:
            return True, None
        return False, None
    if node.get('kind') == 'text':
        try:
            return True, _clean_hud_text(graph.menu.text(node))
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return True, None
    txts = _collect_named_texts(graph, node, max_nodes=8)
    for _n, val in txts:
        cleaned = _clean_hud_text(val)
        if cleaned:
            return True, cleaned
    return True, None


def _read_refs_or_child_texts_batch(
    graph: DiscoveryPacket,
    owner_obj: dict | None,
    owner_node: dict | None,
    field_names: tuple[str, ...] | list[str],
    cache: UISessionCache | None,
    *,
    max_depth: int = 3,
    case_insensitive: bool = False,
) -> dict[str, str | None]:
    """Batch-read multiple TextField/Label references or fallback display children on one owner."""
    names = tuple(field_names)
    if not names:
        return {}
    io = getattr(graph, 'io', None)
    base = getattr(graph, 'base', None)
    if (owner_obj is None
            or io is None
            or type(base) is not int
            or not base
            or not hasattr(graph, 'instance')
            or not hasattr(graph, 'ensure_catalog')
            or len(names) <= 1
            or not callable(getattr(io, 'read_many', None))):
        if owner_obj is None and owner_node is not None and len(names) > 1:
            matched = _find_visible_children_map(
                graph, owner_node, names, max_depth=max_depth, case_insensitive=case_insensitive,
            )
            return {
                n: (_read_node_first_text(graph, matched[n], max_nodes=12) if n in matched else None)
                for n in names
            }
        return {
            n: _read_ref_or_child_text(
                graph, owner_obj, owner_node, n, cache,
                max_depth=max_depth, case_insensitive=case_insensitive,
            )
            for n in names
        }

    results: dict[str, str | None] = {n: None for n in names}
    unresolved: list[str] = []
    s, owner_slot = owner_obj['as3'], owner_obj['owner_slot']
    to_read: list[tuple[str, int, tuple[int, int, int, int, int]]] = []
    for name in names:
        off = _resolve_slot_offset(graph, owner_obj, name, 'reference_wrapper', cache)
        if off is not None:
            to_read.append((name, off, (s + off, 8, owner_slot, s, off + 8)))
        else:
            unresolved.append(name)

    if to_read:
        try:
            raws = _read_many_chunked(io, tuple(e[2] for e in to_read))
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return {
                n: _read_ref_or_child_text(
                    graph, owner_obj, owner_node, n, cache,
                    max_depth=max_depth, case_insensitive=case_insensitive,
                )
                for n in names
            }
        non_null: list[tuple[str, int, int]] = []
        for (name, off, _key), raw in zip(to_read, raws):
            if len(raw) == 8:
                child = struct.unpack('<Q', raw)[0]
                if child and not (child & 3) and 0 < child < _AS3_USER_LIMIT:
                    non_null.append((name, child, s + off))
                    continue
            unresolved.append(name)

        if non_null:
            profile = scaleform_profile_for(io)
            try:
                vt_raws = _read_many_chunked(io, tuple(
                    (child, 8, slot, child, 0x90) for _n, child, slot in non_null)) if profile is not None else ()
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                vt_raws = ()
            if len(vt_raws) == len(non_null):
                for (name, child, slot), vt_raw in zip(non_null, vt_raws):
                    if len(vt_raw) != 8:
                        unresolved.append(name)
                        continue
                    vt_rva = struct.unpack('<Q', vt_raw)[0] - base
                    if vt_rva == profile.text_instance_vtable:
                        is_text = True
                    elif vt_rva in profile.display_as3_vtables:
                        is_text = False
                    else:
                        unresolved.append(name)
                        continue
                    try:
                        ref = graph.instance(child, slot, text=is_text)
                    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                        raise
                    except Exception:
                        unresolved.append(name)
                        continue
                    resolved, txt = _extract_text_from_ref(graph, ref)
                    if resolved:
                        results[name] = txt
                    else:
                        unresolved.append(name)
            else:
                unresolved.extend(name for name, _c, _s in non_null)

    if unresolved and owner_node is not None:
        matched = _find_visible_children_map(
            graph, owner_node, unresolved, max_depth=max_depth, case_insensitive=case_insensitive,
        )
        for name, ch_node in matched.items():
            results[name] = _read_node_first_text(graph, ch_node, max_nodes=12)
    return results


def _read_refs_or_child_nodes_batch(
    graph: DiscoveryPacket,
    owner_obj: dict | None,
    owner_node: dict | None,
    field_names: tuple[str, ...] | list[str],
    cache: UISessionCache | None,
    *,
    max_depth: int = 3,
) -> dict[str, tuple[dict | None, dict | None]]:
    """Batch-read multiple DisplayObject child references or fallback display children on one owner."""
    names = tuple(field_names)
    if not names:
        return {}
    io = getattr(graph, 'io', None)
    if (owner_obj is None
            or io is None
            or not hasattr(graph, 'instance')
            or not hasattr(graph, 'ensure_catalog')
            or len(names) <= 1
            or not callable(getattr(io, 'read_many', None))):
        if owner_obj is None and owner_node is not None and len(names) > 1:
            matched = _find_visible_children_map(graph, owner_node, names, max_depth=max_depth)
            out: dict[str, tuple[dict | None, dict | None]] = {n: (None, None) for n in names}
            if matched:
                m_items = list(matched.items())
                objs = _from_displays_batch(graph, [node for _n, node in m_items])
                for (n, node), obj in zip(m_items, objs):
                    out[n] = (obj, node)
            return out
        return {n: _read_ref_or_child_node(graph, owner_obj, owner_node, n, cache, max_depth=max_depth) for n in names}

    refs = _read_references_fast(graph, owner_obj, names, cache)
    out = {}
    unresolved: list[str] = []
    for name in names:
        ref = refs.get(name)
        if ref is not None:
            if ref.get('own_visible') is False:
                out[name] = (None, None)
                continue
            disp = ref.get('display')
            if disp in graph.nodes:
                dnode = _display_node_with_name(graph, disp, path=[])
                if dnode.get('own_visible') is False:
                    out[name] = (None, None)
                    continue
                out[name] = (ref, dnode)
            else:
                out[name] = (ref, None)
        else:
            out[name] = (None, None)
            unresolved.append(name)

    if unresolved and owner_node is not None:
        matched = _find_visible_children_map(graph, owner_node, unresolved, max_depth=max_depth)
        if matched:
            m_items = list(matched.items())
            objs = _from_displays_batch(graph, [node for _n, node in m_items])
            for (n, node), obj in zip(m_items, objs):
                out[n] = (obj, node)
    return out


def _batch_menu_strings(
    io,
    menu,
    specs: list[tuple[int, int]],
) -> list[str | None]:
    """Batch-read Scaleform ancestor display name strings when using standard MenuPacket.string."""
    if not specs:
        return []
    out: list[str | None] = [None] * len(specs)
    can_batch = (
        len(specs) > 1
        and callable(getattr(io, 'read_many', None))
        and getattr(getattr(menu, 'string', None), '__func__', None) is MenuPacket.string
        and getattr(menu, 'io', None) is io
    )
    if can_batch:
        max_bytes = getattr(getattr(menu, 'limits', None), 'max_string_bytes', 256)
        try:
            hdrs = _read_many_chunked(io, tuple((nn, 40, slot, nn, 40) for nn, slot in specs))
            pay_items: list[tuple[int, int]] = []
            pay_keys: list[tuple[int, int, int, int, int]] = []
            for idx, ((nn, _slot), hdr) in enumerate(zip(specs, hdrs)):
                if len(hdr) != 40:
                    continue
                ptr = struct.unpack_from('<Q', hdr, 0)[0]
                cnt = struct.unpack_from('<I', hdr, 32)[0]
                if cnt > max_bytes or (cnt and (not ptr or ptr >= _AS3_USER_LIMIT)):
                    continue
                if cnt == 0:
                    out[idx] = ''
                else:
                    pay_items.append((idx, cnt))
                    pay_keys.append((ptr, cnt, nn, ptr, cnt))
            if pay_keys:
                raws = _read_many_chunked(io, tuple(pay_keys))
                for (idx, cnt), raw in zip(pay_items, raws):
                    if len(raw) == cnt:
                        try:
                            out[idx] = raw.decode('utf-8', 'strict')
                        except Exception:
                            out[idx] = None
            return out
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            out = [None] * len(specs)

    for idx, (nn, slot) in enumerate(specs):
        try:
            out[idx] = menu.string(nn, slot)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            out[idx] = None
    return out


def _batch_from_display(graph: DiscoveryPacket, items) -> list[dict | None]:
    """Batch-resolve display nodes on live packets; preserve _safe_from_display on fake graphs."""
    items_list = list(items)
    if not items_list:
        return []
    io = getattr(graph, 'io', None)
    if (io is None
            or not callable(getattr(io, 'read_many', None))
            or type(getattr(graph, 'base', None)) is not int
            or not isinstance(getattr(graph, 'nodes', None), dict)
            or len(items_list) <= 1):
        out: list[dict | None] = []
        for entry in items_list:
            if isinstance(entry, dict):
                out.append(_safe_from_display(graph, entry))
            else:
                try:
                    out.append(graph.from_display(entry[0], entry[1]))
                except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                    raise
                except Exception:
                    out.append(None)
        return out
    return _from_displays_batch(graph, items_list)


_LIVE_ERRORS = (NativeReadError, UIReadAborted, PacketAnchorChanged)


def _children(graph: Any, node: dict) -> list[dict]:
    try:
        return list(graph.menu.children(node))
    except _LIVE_ERRORS:
        raise
    except Exception:
        return []


def _class_of(graph: Any, obj: dict | None, cache: UISessionCache | None) -> str:
    """The short class name, or '' for a plain container."""
    if obj is None:
        return ''
    try:
        return _short_class_name(_cached_class_name(graph, obj, cache)) or ''
    except _LIVE_ERRORS:
        raise
    except Exception:
        return ''


def _find_class(
    graph: Any, node: dict, wanted: str, cache: UISessionCache | None, *, skip: tuple[str, ...] = (), depth: int = 6,
) -> list[tuple[dict, dict]]:
    """Visible parts of one class below ``node``, in drawing order, without looking inside a match.

    Many containers have no name in the game, so their class is what identifies them.
    """
    kids = [c for c in _children(graph, node)
            if c.get('kind') == 'container' and c.get('own_visible') is not False]
    found: list[tuple[dict, dict]] = []
    for kid, obj in zip(kids, _batch_from_display(graph, kids) if kids else ()):
        cls = _class_of(graph, obj, cache)
        if cls == wanted:
            found.append((kid, obj))
        elif depth > 1 and cls not in skip:
            found.extend(_find_class(graph, kid, wanted, cache, skip=skip, depth=depth - 1))
    return found
