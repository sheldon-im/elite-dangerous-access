"""Fire Groups tab: what each weapon or scanner does in each group, one cell at a time and as a summary.

Rows are weapons and scanners, columns are groups, and a cell is empty, primary or secondary fire. Seen on
build b1e9c86c on 2026-12-24: the row parts change places in memory after an assignment, so only the list
``VMenu._visibleItemRenderers`` gives their order on screen.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import struct
import time
from typing import Any

from native.hubs.scaleform.constants import VECTOR_OBJECT_VTABLE, VECTOR_STORAGE_VTABLE
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.hubs.scaleform._i18n import _pick, _plural_en, _t, _is_korean
from native.hubs.scaleform.dom import _collect_named_texts
from native.hubs.scaleform.focus_format import _order_and_clean_texts
from native.hubs.scaleform.labels import _short_class_name
from native.hubs.scaleform.memory import (
    _AS3_USER_LIMIT, _decode_scalar_field, _read_field_fast as _orig_read_field_fast,
    _read_many_chunked, _read_plain_ref_ptr, _resolve_slot_offset,
)

_read_field_fast = _orig_read_field_fast
from native.hubs.scaleform.models import UISessionCache
from native.hubs.scaleform.screens._batch import _LIVE_ERRORS, _batch_from_display, _children, _class_of, _find_class
from native.hubs.scaleform.screens.cockpit_panels import _read_fire_group_column_labels

SELECTOR_CLASS = 'components.fireGroups::FireGroupSelector'
_EMPTY, _PRIMARY, _SECONDARY = 0, 1, 2
_VALUE_KIND_OBJECT = 0x0C
_MAX_ROWS = 64
_SCAN_SECONDS = 1.0
_ORDINALS_EN = ('First', 'Second', 'Third', 'Fourth', 'Fifth', 'Sixth', 'Seventh', 'Eighth', 'Ninth', 'Tenth',
                'Eleventh', 'Twelfth')


@dataclass(frozen=True)
class FireGroupRow:
    """One weapon or scanner. ``states`` has one entry per column, None where the cell could not be read."""

    address: int
    name: str
    states: tuple[int | None, ...]
    number: int = 0  # its place among the rows with the same name, from 1, or 0 when there is only one


def _state_text(state: int | None) -> str | None:
    return {
        _EMPTY: _pick('비어 있음', 'empty'),
        _PRIMARY: _pick('1차 발사', 'primary fire'),
        _SECONDARY: _pick('2차 발사', 'secondary fire'),
    }.get(state)


def _group_text(label: str) -> str:
    return _pick('새 그룹', 'new group') if label == '+' else _t('그룹 {}', 'group {}', label)


def _numbered_name(row: FireGroupRow) -> str:
    if not row.number:
        return row.name
    if _is_korean():
        return f'{row.number}번째 {row.name}'
    if row.number <= len(_ORDINALS_EN):
        return f'{_ORDINALS_EN[row.number - 1]} {row.name}'
    return f'{row.name} number {row.number}'


def _number_rows(rows: list[FireGroupRow]) -> tuple[FireGroupRow, ...]:
    """Number the rows that share a name, in screen order."""
    names = [r.name for r in rows]
    seen: dict[str, int] = {}
    out = []
    for row in rows:
        seen[row.name] = seen.get(row.name, 0) + 1
        out.append(replace(row, number=seen[row.name] if names.count(row.name) > 1 else 0))
    return tuple(out)


def _names_together(chosen: list[FireGroupRow], rows: tuple[FireGroupRow, ...]) -> str:
    """List rows, as "2 Pulse Lasers" when every row of that name is among them."""
    parts: list[str] = []
    for row in chosen:
        total = sum(r.name == row.name for r in rows)
        if total > 1 and sum(r.name == row.name for r in chosen) == total:
            text = f'{row.name} {total}개' if _is_korean() else _plural_en(total, row.name)
        else:
            text = _numbered_name(row)
        if text not in parts:
            parts.append(text)
    return ', '.join(parts) if parts else _pick('없음', 'nothing')


def summary_lines(rows: tuple[FireGroupRow, ...], columns: list[str]) -> tuple[str, ...]:
    """Two lines for each group and one for what is in no group. Nothing if any cell is unknown."""
    groups = [(i, label) for i, label in enumerate(columns) if label != '+']
    if not rows or not groups:
        return ()
    for row in rows:
        if any(i >= len(row.states) or row.states[i] not in (_EMPTY, _PRIMARY, _SECONDARY) for i, _l in groups):
            return ()
    lines = []
    for i, label in groups:
        for state, word in ((_PRIMARY, _pick('1차', 'primary')), (_SECONDARY, _pick('2차', 'secondary'))):
            chosen = _names_together([r for r in rows if r.states[i] == state], rows)
            lines.append(_t('그룹 {}, {}: {}', 'Group {}, {}: {}', label, word, chosen))
    unused = [r for r in rows if not any(r.states[i] for i, _l in groups)]
    lines.append(_t('배정 안 됨: {}', 'Not assigned: {}', _names_together(unused, rows)))
    return tuple(lines)


def _row_parts(graph: Any, node: dict, cache: UISessionCache | None) -> tuple[list[dict], list[tuple[dict, dict]]]:
    """Return the row's own parts, such as its name, and its visible cells with their script objects."""
    shown = [c for c in _children(graph, node)[:24] if c.get('own_visible') is not False]
    boxes = [c for c in shown if c.get('kind') == 'container']
    cells = []
    for box, obj in zip(boxes, _batch_from_display(graph, boxes) if boxes else ()):
        if _class_of(graph, obj, cache) == 'FireGroupSelector':
            cells.append((box, obj))
    taken = {box['address'] for box, _obj in cells}
    return [c for c in shown if c['address'] not in taken], cells


def _part_texts(graph: Any, parts: list[dict], *, max_nodes: int = 12) -> tuple[str, ...]:
    named = [pair for part in parts for pair in _collect_named_texts(graph, part, max_nodes=max_nodes)]
    return _order_and_clean_texts(named)[0]


def _cell_state(graph: Any, cell: tuple[dict, dict], cache: UISessionCache | None) -> int | None:
    """0 empty, 1 primary, 2 secondary. The number drawn in the cell stands in for a field that is missing."""
    box, obj = cell
    for kind in ('int32', 'uint32'):
        try:
            value = _read_field_fast(graph, obj, '_currentState', kind, cache)
        except _LIVE_ERRORS:
            raise
        except Exception:
            value = None
        if type(value) is int:
            return value if value in (_EMPTY, _PRIMARY, _SECONDARY) else None
    texts = _part_texts(graph, [box])
    return {(): _EMPTY, ('1',): _PRIMARY, ('2',): _SECONDARY}.get(texts)


def _cell_states_batch(
    graph: Any,
    cells: list[tuple[dict, dict]],
    cache: UISessionCache | None,
) -> tuple[int | None, ...]:
    """Batch-read _currentState across cells via read_many while preserving fallback and test seams."""
    if not cells:
        return ()
    io = getattr(graph, 'io', None)
    if (_read_field_fast is not _orig_read_field_fast
            or io is None
            or not hasattr(graph, 'ensure_catalog')
            or len(cells) <= 1
            or not callable(getattr(io, 'read_many', None))):
        return tuple(_cell_state(graph, c, cache) for c in cells)

    states: list[int | None] = [None] * len(cells)
    decoded = [False] * len(cells)
    to_read: list[tuple[int, str, tuple[int, int, int, int, int]]] = []
    for idx, (_box, obj) in enumerate(cells):
        for kind in ('int32', 'uint32'):
            off = _resolve_slot_offset(graph, obj, '_currentState', kind, cache)
            if off is not None:
                as3 = obj['as3']
                to_read.append((idx, kind, (as3 + off, 4, obj['owner_slot'], as3, off + 4)))
                break

    if to_read:
        try:
            raws = _read_many_chunked(io, tuple(entry[2] for entry in to_read))
        except _LIVE_ERRORS:
            raise
        except Exception:
            return tuple(_cell_state(graph, c, cache) for c in cells)
        for (idx, kind, _key), raw in zip(to_read, raws):
            try:
                val = _decode_scalar_field(kind, raw) if len(raw) == 4 else None
            except Exception:
                val = None
            if type(val) is int:
                states[idx] = val if val in (_EMPTY, _PRIMARY, _SECONDARY) else None
                decoded[idx] = True

    for idx, (box, _obj) in enumerate(cells):
        if not decoded[idx]:
            texts = _part_texts(graph, [box])
            states[idx] = {(): _EMPTY, ('1',): _PRIMARY, ('2',): _SECONDARY}.get(texts)
    return tuple(states)


def _renderer_order(graph: Any, menu_obj: dict, cache: UISessionCache | None) -> list[int] | None:
    """Script addresses of the menu's rows in screen order, or None when the list can't be read."""
    io = getattr(graph, 'io', None)
    if io is None or not hasattr(graph, 'ensure_catalog'):
        order = (menu_obj.get('values') or {}).get('_visibleItemRenderers')
        return order if isinstance(order, list) else None
    # The same Vector layout as HelpPacket.logical_renderers in native/scaleform/menu_packet.py.
    vector = _read_plain_ref_ptr(
        graph, menu_obj['as3'], menu_obj['owner_slot'], menu_obj['traits'], '_visibleItemRenderers', cache,
    )
    if vector is None:
        return None
    addr, slot = vector
    if not 0x10000 <= addr < _AS3_USER_LIMIT or addr & 7:
        return None
    try:
        head = io.read(addr, 0x78, slot, addr, 0x78)
        values, length = struct.unpack_from('<2Q', head, 0x58)
        if (struct.unpack_from('<Q', head)[0] != graph.base + VECTOR_OBJECT_VTABLE
                or struct.unpack_from('<Q', head, 0x40)[0] != graph.base + VECTOR_STORAGE_VTABLE
                or not 0 < length <= _MAX_ROWS
                or not 0x10000 <= values < _AS3_USER_LIMIT or values & 7):
            return None
        raw = io.read(values, length * 32, addr + 0x58, values, length * 32)
    except _LIVE_ERRORS:
        raise
    except Exception:
        return None
    order = []
    for i in range(length):
        flags = struct.unpack_from('<I', raw, i * 32)[0]
        ptr = struct.unpack_from('<Q', raw, i * 32 + 16)[0]
        if (flags & 0x1F) != _VALUE_KIND_OBJECT or flags & 0x200 or not 0x10000 <= ptr < _AS3_USER_LIMIT or ptr & 7:
            return None
        order.append(ptr)
    return order


def _read_rows(graph: Any, panel: dict, cache: UISessionCache | None) -> tuple[FireGroupRow, ...] | None:
    """Read every row in screen order. None when any part is missing, because a guess could swap two lasers."""
    if getattr(graph, 'io', None) is not None and type(getattr(graph, 'base', None)) is int:
        graph = DiscoveryPacket(graph.io, graph.base)  # its own part list, apart from the focus walk's
    panel = {**panel, 'path': []}
    menus = _find_class(graph, panel, 'VMenu', cache, skip=(
        'FireGroupColumn', 'FireGroupTooltipContainer', 'FireGroupSeparator'))
    rows: list[FireGroupRow] = []
    for menu, menu_obj in menus:
        if menu.get('own_visible') is False:
            continue
        by_script = {obj['as3']: node for node, obj in _find_class(graph, menu, 'FireGroupRow', cache, depth=3)}
        order = _renderer_order(graph, menu_obj, cache)
        if order is None or len(rows) + len(order) > _MAX_ROWS or any(ptr not in by_script for ptr in order):
            return None
        row_entries: list[tuple[dict, str, list[tuple[dict, dict]]]] = []
        for ptr in order:
            node = by_script[ptr]
            parts, cells = _row_parts(graph, node, cache)
            texts = _part_texts(graph, parts, max_nodes=24)
            if not texts:
                return None
            row_entries.append((node, texts[0], cells))
        flat_cells = [c for _n, _t, cells in row_entries for c in cells]
        flat_states = _cell_states_batch(graph, flat_cells, cache)
        pos = 0
        for node, row_name, cells in row_entries:
            n_cells = len(cells)
            rows.append(FireGroupRow(node['address'], row_name, flat_states[pos:pos + n_cells]))
            pos += n_cells
    return _number_rows(rows)


def _scan(
    graph: Any, ancestors: tuple[tuple[dict, str | None], ...], columns: list[str], key: tuple,
    cache: UISessionCache | None,
) -> tuple[tuple[FireGroupRow, ...], tuple[str, ...]]:
    """All rows and the summary, read again when the focused cell changes and at least once a second."""
    kept = getattr(cache, 'fire_groups', None)
    now = time.monotonic()
    if kept is not None and kept[0] == key and 0 <= now - kept[1] < _SCAN_SECONDS:
        return kept[2], kept[3]
    panel = next((n for n, cls in reversed(ancestors) if _short_class_name(cls) == 'FireGroupManagementPanel'), None)
    try:
        rows = _read_rows(graph, panel, cache) if panel is not None else None
    except _LIVE_ERRORS:
        raise
    except Exception:
        rows = None  # the focused cell is still read out without the rest
    rows = rows or ()
    lines = summary_lines(rows, columns)
    if cache is not None:
        cache.fire_groups = (key, now, rows, lines)
    return rows, lines


def check_fire_group_row_focus(
    graph: DiscoveryPacket,
    node: dict,
    *,
    cache: UISessionCache | None,
    ancestors: tuple[tuple[dict, str | None], ...],
    section_name: str | None,
    section_label: str | None,
    popup_label: str | None,
    focused_index: int | None,
) -> dict[str, Any] | None:
    """Detect the focused cell by its visible focusIndicator and describe that cell alone."""
    parts, cells = _row_parts(graph, node, cache)
    for col, cell in enumerate(cells):
        if any(c.get('name') == 'focusIndicator' and c.get('own_visible') is not False
               for c in _children(graph, cell[0])[:12]):
            break
    else:
        return None
    texts = list(_part_texts(graph, parts, max_nodes=24))
    state = _cell_state(graph, cell, cache)
    columns = _read_fire_group_column_labels(graph, ancestors, cache)
    label = columns[col] if col < len(columns) else chr(ord('A') + col)
    key = (node['address'], focused_index, col, state, tuple(columns), _is_korean())
    rows, lines = _scan(graph, ancestors, columns, key, cache)
    row = next((r for r in rows if r.address == node['address']), None)
    if row is not None and texts and texts[0] == row.name:
        texts[0] = _numbered_name(row)
    # The last two texts are always the group and what the cell holds.
    return {
        'section_name': section_name,
        'section_label': section_label,
        'popup_label': popup_label,
        'control_name': f'fire_group_col_{col}',
        'control_class': SELECTOR_CLASS,
        'texts': (*texts, _group_text(label), _state_text(state) or _pick('알 수 없음', 'unknown')),
        'description': None,
        'focused_index': focused_index,
        'enabled': True,
        'toggled': None,
        'expanded': None,
        'reader_lines': lines,
    }
