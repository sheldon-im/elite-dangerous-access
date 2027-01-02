"""Bounded Hypothesis-C AS3 slot reflection fallback for unlabelled Scaleform controls.

Constraints enforced by design (never modifying as3_catalog.py or memory.py):
1. Batch-only cold reflection: strictly gated on
   ``getattr(getattr(io, 'session', None), 'supports_read_batch', False) is True``
   and ``callable(getattr(io, 'read_many', None))``. Sequential fallback never triggers
   cold reflection.
2. Per-control slot cap: ``MAX_REFLECTED_SLOTS = 256``.
3. Per-tick cold cap: ``MAX_NEW_TRAITS_PER_TICK = 2`` distinct ``traits_ptr`` per tick;
   warm lookups read directly from ``UISessionCache.reflected_slot_schemas`` with 0 catalog IPCs.
4. Fail-closed text sanitization: strips/rejects ``$...;`` Frontier tokens, HTML,
   auto-generated ``instance\\d+`` names, and ``unknown``/empty placeholders.
"""
from __future__ import annotations

import math
import re
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.packet_session import PacketAnchorChanged
from native.core.frontier_tokens import is_frontier_token_start
from native.hubs.scaleform.as3_catalog import catalog_slots
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.hubs.scaleform.focus_format import _clean_text_token
from native.hubs.scaleform.labels import (
    _is_interactive_control_class,
    _is_slider_class,
    _is_stepper_class,
    _short_class_name,
)
from native.hubs.scaleform.memory import (
    _AS3_USER_LIMIT,
    _DATA_SLOT_STORAGES,
    _FIELD_KIND_SIZES,
    _bind_item_traits,
    _bulk_cache_catalog,
    _decode_scalar_field,
    _read_as3_string_nodes_batch,
    _read_many_chunked,
    _resolve_item_root_and_holder,
)
from native.hubs.scaleform.models import UIReadAborted, UISessionCache

MAX_REFLECTED_SLOTS = 256
MAX_NEW_TRAITS_PER_TICK = 2
MAX_REFLECTED_TRAITS = 512

_PRIMARY_LABEL_SLOTS: tuple[str, ...] = (
    'label', '_label',
    'title', '_title',
    'displayName', '_displayName',
    'header', '_header',
    'heading', '_heading',
    'text', '_text',
    'caption', '_caption',
    'name', '_name',
)
_SECONDARY_TEXT_SLOTS: tuple[str, ...] = (
    'value', '_value',
    'status', '_status',
    'tooltip', '_tooltip',
    'prompt', '_prompt',
    'defaultPrompt', '_defaultPrompt',
    'subLabel', '_subLabel',
    'info', '_info',
)
_DESCRIPTION_SLOTS: tuple[str, ...] = (
    'description', '_description',
    'tooltipDescription', '_tooltipDescription',
    'subtitle', '_subtitle',
    'subTitle', '_subTitle',
    'details', '_details',
    'summary', '_summary',
    'body', '_body',
    'helpText', '_helpText',
)
_VALUE_SCALAR_SLOTS: tuple[str, ...] = (
    'value', '_value', 'currentValue', '_currentValue',
)
_ENABLED_STATE_SLOTS: tuple[str, ...] = ('_enabled', 'enabled', '_selectable', 'selectable')
_TOGGLED_STATE_SLOTS: tuple[str, ...] = ('_toggled', 'toggled', '_selected', 'selected', '_checked', 'checked')
_EXPANDED_STATE_SLOTS: tuple[str, ...] = ('_expanded', 'expanded', '_menuVisible', '_isExpanded')

_SAFE_STRING_SUFFIXES: tuple[str, ...] = (
    'Label', 'Title', 'Text', 'Header', 'Heading', 'Caption', 'Status', 'Value', 'Name',
)
_EXCLUDED_STRING_SUBSTRINGS: tuple[str, ...] = (
    'font', 'icon', 'skin', 'asset', 'image', 'class', 'style',
    'color', 'colour', 'format', 'url', 'swf', 'context', 'key', 'token',
)
_INSTANCE_AUTO_NAME_RE = re.compile(r'^instance\d+$', re.IGNORECASE)
_FRONTIER_RAW_TOKEN_RE = re.compile(r'\$[A-Za-z_#][^;\s]*;?')
_PLACEHOLDER_WORDS = frozenset({'unknown', 'null', 'undefined', 'nan', 'none'})


def _clean_reflected_text(raw: Any, *, slot_name: str = '') -> str | None:
    """Sanitize a reflected AS3 string slot and reject raw $...; tokens or unknown guesses."""
    if not isinstance(raw, str) or '\0' in raw:
        return None
    if _FRONTIER_RAW_TOKEN_RE.search(raw):
        return None
    for idx in range(len(raw)):
        if raw[idx] == '$' and is_frontier_token_start(raw, idx):
            return None
    cleaned = _clean_text_token(raw)
    if not cleaned:
        return None
    if _FRONTIER_RAW_TOKEN_RE.search(cleaned):
        return None
    low = cleaned.strip().casefold()
    if low in _PLACEHOLDER_WORDS:
        return None
    if slot_name in ('name', '_name') and _INSTANCE_AUTO_NAME_RE.match(cleaned.strip()):
        return None
    if _INSTANCE_AUTO_NAME_RE.match(cleaned.strip()):
        return None
    return cleaned


def _supports_batch_reflection(io: Any) -> bool:
    if io is None:
        return False
    sess = getattr(io, 'session', None)
    return (
        getattr(sess, 'supports_read_batch', False) is True
        and callable(getattr(io, 'read_many', None))
    )


def _sync_tick_window(cache: UISessionCache, io: Any) -> None:
    sess = getattr(io, 'session', None)
    tick_token = (id(io), getattr(sess, 'packet_id', None))
    if cache._reflection_tick_token is None:
        cache._reflection_tick_token = tick_token
    elif cache._reflection_tick_token != tick_token:
        cache.begin_tick(tick_token)


def _build_abortable_read_many(io: Any):
    read_many = getattr(io, 'read_many', None)
    if not callable(read_many):
        return None
    check_abort = getattr(io, '_check_abort', None)
    if not callable(check_abort):
        return read_many

    def _abortable_read_many(keys, _rm=read_many, _chk=check_abort):
        _chk()
        return _rm(keys)

    cap = getattr(read_many, 'max_batch_bytes', None)
    if type(cap) is not int or cap <= 0:
        sess = getattr(io, 'session', None)
        if sess is not None:
            try:
                from native.collector.batching import resolve_batch_limits
                cap = resolve_batch_limits(sess)[1]
            except Exception:
                cap = getattr(sess, 'effective_max_batch_bytes', None)
                if type(cap) is not int or cap <= 0:
                    cap = getattr(sess, 'max_read_batch_bytes', None)
    if type(cap) is int and 0 < cap <= 262144:
        _abortable_read_many.max_batch_bytes = cap
    return _abortable_read_many


def _extract_schema_from_catalog(catalog: dict[str, Any]) -> dict[str, tuple[str, int]]:
    schema: dict[str, tuple[str, int]] = {}
    for cont in catalog.get('containers', ()):
        for slot in cont.get('slots', ()):
            sname = slot.get('name')
            storage = slot.get('storage')
            off = slot.get('offset_or_index')
            if (
                not isinstance(sname, str)
                or not sname
                or storage not in _DATA_SLOT_STORAGES
                or type(off) is not int
                or not (0 <= off <= 65528)
            ):
                continue
            if sname not in schema:
                schema[sname] = (storage, off)
    return schema


def reflect_traits_schema(
    graph: DiscoveryPacket,
    item: dict[str, Any] | None,
    cache: UISessionCache | None,
    *,
    max_slots: int = MAX_REFLECTED_SLOTS,
    max_new_traits_per_tick: int = MAX_NEW_TRAITS_PER_TICK,
) -> dict[str, tuple[str, int]] | None:
    """Return bounded AS3 data-slot schema for ``item['traits']`` (warm cache or batch-only cold)."""
    if not isinstance(item, dict) or cache is None:
        return None
    traits = item.get('traits')
    as3 = item.get('as3')
    owner_slot = item.get('owner_slot')
    if type(traits) is not int or traits <= 0:
        return None

    cached_schema = cache.reflected_slot_schemas.get(traits)
    if cached_schema is not None:
        _bind_item_traits(graph, item, traits, cache)
        return cached_schema

    io = getattr(graph, 'io', None)
    if not _supports_batch_reflection(io):
        return None

    if type(as3) is not int or as3 <= 0 or type(owner_slot) is not int or owner_slot <= 0:
        return None
    if not 1 <= max_slots <= MAX_REFLECTED_SLOTS:
        return None

    _sync_tick_window(cache, io)
    if traits in cache._tick_reflected_traits:
        return None
    if len(cache._tick_reflected_traits) >= max_new_traits_per_tick:
        return None
    cache._tick_reflected_traits.add(traits)

    current_catalogs = getattr(graph, 'current_catalogs', None)
    catalog: dict[str, Any] | None = None
    if isinstance(current_catalogs, dict) and traits in current_catalogs:
        existing = current_catalogs[traits]
        if type(existing.get('total_slots')) is int and existing['total_slots'] <= max_slots:
            catalog = existing
        else:
            return None

    if catalog is None:
        read_many_fn = _build_abortable_read_many(io)
        if read_many_fn is None:
            return None
        depth = 12
        menu = getattr(graph, 'menu', None)
        if menu is not None and callable(getattr(menu, 'check_slot_chain', None)):
            try:
                depth = min(12, max(1, int(menu.check_slot_chain(traits, as3 + 0x28))))
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except ValueError:
                return None
        build_id = getattr(getattr(io, 'session', None), 'build_id', None)
        try:
            catalog = catalog_slots(
                io.read,
                build_id=build_id,
                instance=as3,
                instance_owner_slot=owner_slot,
                traits=traits,
                max_depth=depth,
                max_slots=max_slots,
                read_values=False,
                read_many=read_many_fn,
            )
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except ValueError:
            return None
        if type(catalog.get('total_slots')) is not int or catalog['total_slots'] > max_slots:
            return None
        if isinstance(current_catalogs, dict):
            current_catalogs.setdefault(traits, catalog)

    schema = _extract_schema_from_catalog(catalog)
    if len(cache.reflected_slot_schemas) >= MAX_REFLECTED_TRAITS:
        cache.reflected_slot_schemas.pop(next(iter(cache.reflected_slot_schemas)), None)
    cache.reflected_slot_schemas[traits] = schema
    root_addr, holder_addr = _resolve_item_root_and_holder(graph, item, cache)
    if traits not in cache.cataloged_traits:
        _bulk_cache_catalog(traits, catalog, cache, holder_addr=holder_addr, root_addr=root_addr)
    else:
        _bind_item_traits(graph, item, traits, cache)
    return schema


def _select_candidate_slots(
    schema: dict[str, tuple[str, int]],
    *,
    short_cls: str,
) -> tuple[
    list[tuple[str, int]],
    list[tuple[str, int]],
    list[tuple[str, str, int]],
    list[tuple[str, int]],
]:
    """Select bounded text, description, scalar-value, and boolean-state candidate slots."""
    text_slots: list[tuple[str, int]] = []
    desc_slots: list[tuple[str, int]] = []
    seen_str: set[str] = set()

    for name in _PRIMARY_LABEL_SLOTS + _SECONDARY_TEXT_SLOTS:
        spec = schema.get(name)
        if spec is not None and spec[0] == 'string_node' and name not in seen_str:
            seen_str.add(name)
            text_slots.append((name, spec[1]))
            if len(text_slots) >= 6:
                break

    if len(text_slots) < 4:
        for name, (storage, off) in schema.items():
            if storage != 'string_node' or name in seen_str or name in _DESCRIPTION_SLOTS:
                continue
            low = name.casefold()
            if any(bad in low for bad in _EXCLUDED_STRING_SUBSTRINGS):
                continue
            if name.endswith(_SAFE_STRING_SUFFIXES):
                seen_str.add(name)
                text_slots.append((name, off))
                if len(text_slots) >= 6:
                    break

    for name in _DESCRIPTION_SLOTS:
        spec = schema.get(name)
        if spec is not None and spec[0] == 'string_node' and name not in seen_str:
            seen_str.add(name)
            desc_slots.append((name, spec[1]))
            if len(desc_slots) >= 3:
                break

    scalar_slots: list[tuple[str, str, int]] = []
    is_value_widget = (
        _is_stepper_class(short_cls)
        or _is_slider_class(short_cls)
        or any(tok in short_cls for tok in ('Stepper', 'Slider', 'Dial', 'Gauge', 'Progress'))
    )
    if is_value_widget:
        for name in _VALUE_SCALAR_SLOTS:
            spec = schema.get(name)
            if spec is not None and spec[0] in ('int32', 'uint32', 'number'):
                scalar_slots.append((name, spec[0], spec[1]))
                if len(scalar_slots) >= 2:
                    break

    bool_slots: list[tuple[str, int]] = []
    seen_bool: set[str] = set()
    for name in _ENABLED_STATE_SLOTS + _TOGGLED_STATE_SLOTS + _EXPANDED_STATE_SLOTS:
        spec = schema.get(name)
        if spec is not None and spec[0] == 'boolean' and name not in seen_bool:
            seen_bool.add(name)
            bool_slots.append((name, spec[1]))

    return text_slots, desc_slots, scalar_slots, bool_slots


def _format_scalar_value(val: Any) -> str | None:
    if type(val) is int:
        return str(val)
    if isinstance(val, float) and math.isfinite(val):
        if abs(val - round(val)) < 1e-4:
            return str(int(round(val)))
        return f'{val:.2f}'.rstrip('0').rstrip('.')
    return None


def reflect_fallback_control_fields(
    graph: DiscoveryPacket,
    item: dict[str, Any] | None,
    cls: str | None,
    cache: UISessionCache | None,
    *,
    max_slots: int = MAX_REFLECTED_SLOTS,
    max_new_traits_per_tick: int = MAX_NEW_TRAITS_PER_TICK,
) -> dict[str, Any] | None:
    """Extract safe candidate text/description/state slots as bounded fallback for unlabelled controls."""
    if not isinstance(item, dict) or cache is None:
        return None
    short_cls = _short_class_name(cls)
    if short_cls and not _is_interactive_control_class(short_cls):
        # Allow unknown/custom controls unless they are pure layout containers without interactive hints.
        if short_cls in ('Box', 'VBox', 'HBox', 'Canvas', 'Content', 'ViewStack', 'ScrollPane'):
            return None

    schema = reflect_traits_schema(
        graph, item, cache,
        max_slots=max_slots,
        max_new_traits_per_tick=max_new_traits_per_tick,
    )
    if not schema:
        return None

    io = getattr(graph, 'io', None)
    as3 = item.get('as3')
    owner_slot = item.get('owner_slot')
    if io is None or type(as3) is not int or as3 <= 0 or type(owner_slot) is not int or owner_slot <= 0:
        return None

    text_slots, desc_slots, scalar_slots, bool_slots = _select_candidate_slots(schema, short_cls=short_cls)
    if not (text_slots or desc_slots or scalar_slots or bool_slots):
        return None

    read_specs: list[tuple[str, str, str, int, tuple[int, int, int, int, int]]] = []
    for name, off in text_slots:
        read_specs.append(('text', name, 'string_node', off, (as3 + off, 8, owner_slot, as3, off + 8)))
    for name, off in desc_slots:
        read_specs.append(('desc', name, 'string_node', off, (as3 + off, 8, owner_slot, as3, off + 8)))
    for name, kind, off in scalar_slots:
        sz = _FIELD_KIND_SIZES[kind]
        read_specs.append(('scalar', name, kind, off, (as3 + off, sz, owner_slot, as3, off + sz)))
    for name, off in bool_slots:
        read_specs.append(('bool', name, 'boolean', off, (as3 + off, 1, owner_slot, as3, off + 1)))

    try:
        raws = _read_many_chunked(io, tuple(entry[4] for entry in read_specs))
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None

    str_targets: list[tuple[str, str, int, int]] = []
    scalar_vals: list[str] = []
    bool_vals: dict[str, bool] = {}

    for (role, name, kind, off, _key), raw in zip(read_specs, raws):
        if role in ('text', 'desc'):
            if len(raw) != 8:
                continue
            node_ptr = struct.unpack('<Q', raw)[0]
            if node_ptr and not (node_ptr & 7) and (0 < node_ptr < _AS3_USER_LIMIT):
                str_targets.append((role, name, node_ptr, as3 + off))
        elif role == 'scalar':
            if len(raw) == _FIELD_KIND_SIZES.get(kind):
                val = _decode_scalar_field(kind, raw)
                txt = _format_scalar_value(val)
                if txt is not None and txt not in scalar_vals:
                    scalar_vals.append(txt)
        elif role == 'bool':
            if len(raw) == 1:
                bval = _decode_scalar_field('boolean', raw)
                if isinstance(bval, bool):
                    bool_vals[name] = bval

    texts: list[str] = []
    desc_parts: list[str] = []
    if str_targets:
        try:
            decoded_strs = _read_as3_string_nodes_batch(
                io, [(nptr, slot) for _r, _nm, nptr, slot in str_targets], max_bytes=256,
            )
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            decoded_strs = [None] * len(str_targets)
        for (role, name, _nptr, _slot), raw_str in zip(str_targets, decoded_strs):
            cleaned = _clean_reflected_text(raw_str, slot_name=name)
            if not cleaned:
                continue
            if role == 'text':
                if cleaned not in texts:
                    texts.append(cleaned)
            elif cleaned not in texts and cleaned not in desc_parts:
                desc_parts.append(cleaned)

    for sval in scalar_vals:
        if sval not in texts:
            texts.append(sval)

    description = ' '.join(desc_parts) if desc_parts else None
    enabled: bool | None = None
    for name in _ENABLED_STATE_SLOTS:
        if name in bool_vals:
            enabled = bool_vals[name]
            break
    toggled: bool | None = None
    for name in _TOGGLED_STATE_SLOTS:
        if name in bool_vals:
            toggled = bool_vals[name]
            break
    expanded: bool | None = None
    for name in _EXPANDED_STATE_SLOTS:
        if name in bool_vals:
            expanded = bool_vals[name]
            break

    if not texts and description is None and enabled is None and toggled is None and expanded is None:
        return None
    return {
        'texts': tuple(texts),
        'description': description,
        'enabled': enabled,
        'toggled': toggled,
        'expanded': expanded,
    }
