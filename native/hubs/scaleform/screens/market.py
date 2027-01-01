"""Commodities Market: the goods list, the details beside it and the window for buying and selling.

Build b1e9c86c, recorded on 2026-12-25. The list draws bare numbers under headings that differ between
the Buy and the Sell tab, so each number gets its meaning here. ``MarketInfoContainer`` holds the details
of the focused goods and is redrawn a moment after the focus moves. ``BuySellPopup`` lists the same
stations under "More Info", where choosing one shows it on the galaxy map.
"""
from __future__ import annotations

import re
import struct
import time
from typing import Any

from native.hubs.scaleform._i18n import _pick, _t
from native.hubs.scaleform.dom import (
    _collect_named_texts, _find_ancestor, _find_visible_child, _read_ref_or_child_node, _safe_from_display,
)
from native.hubs.scaleform.focus_format import _clean_text_token
from native.hubs.scaleform.constants import scaleform_profile_for
from native.hubs.scaleform.labels import _STEPPER_CLASSES
from native.hubs.scaleform.memory import (
    _AS3_USER_LIMIT, _read_dynamic_object_strings,
    _read_field_fast, _read_fields_fast, _read_many_chunked, _read_plain_ref_ptr, _read_string_field_fast,
)
from native.hubs.scaleform.models import UISessionCache
from native.hubs.scaleform.screens._batch import _LIVE_ERRORS, _batch_from_display, _find_class
from native.hubs.scaleform.screens.fire_groups import _renderer_order
from native.hubs.scaleform.screens.navigation import (
    _AS3_ARRAY_DENSE_COUNT_OFFSET, _AS3_ARRAY_LENGTH_OFFSET, _AS3_ARRAY_SPAN, _AS3_ARRAY_VALUES_OFFSET,
    _MAX_LIST_ROWS, _VALUE_KIND_OBJECT,
)
from native.hubs.scaleform.screens.widgets import _read_numeric_stepper_texts

# The details are read this often while the focus stays, and less often once two readings agree.
_SCAN_SECONDS, _SETTLED_SECONDS = 0.5, 5.0
# ``ArrayCollection._source``, the same on every list looked at on build b1e9c86c. The collection draws nothing,
# so the part catalog can't be asked for it. What it points to must have the vtable of an Array.
_COLLECTION_SOURCE_OFFSET = 0x80
# A heading in the goods list has 5 values and an item has 18.
_HEADING_MAX_VALUES = 8
_LONG_LINE = 160
_CREDITS_RE = re.compile(r'^(-?[\d.,\s]*\d) ?Cr\b')
_PLACE_RE = re.compile(r'^(.+?) ?\(([\d.,]+) ?Ly\)$', re.IGNORECASE)
_AMOUNT_RE = re.compile(r'^(\d[\d,]*) ?/ ?(\d[\d,]*)$')
_CATEGORY_PREFIX = '$market_category_'
# The game's own warning beside goods that a mission needs. The row can't wait until the details show it.
_MISSION_GOODS_WARNING = 'Mission goods sell with care'
_ROW_FLAGS = (
    ('_isIllegal', '불법', 'illegal'), ('_isStolen', '훔친 물건', 'stolen'), ('_isRare', '희귀', 'rare'),
    ('_isHighRisk', '고위험', 'high risk'),
)


def _credits(text: str) -> str:
    """'1744 Cr' or '1,744 Cr' as '1,744 credits'. Anything else stays as the game drew it."""
    def words(found: re.Match[str]) -> str:
        amount = found[1]
        if amount.lstrip('-').isdigit():
            amount = f'{int(amount):,}'
        return _t('{} 크레딧', '{} credits', amount)
    return _CREDITS_RE.sub(words, text)


def _texts(graph: Any, node: dict | None, *, max_nodes: int = 16) -> list[tuple[str, str]]:
    if node is None:
        return []
    named = ((name, _clean_text_token(raw)) for name, raw in _collect_named_texts(graph, node, max_nodes=max_nodes))
    return [(name, text) for name, text in named if text]


def _part_text(graph: Any, obj: dict | None, node: dict | None, field: str, cache: UISessionCache | None) -> str:
    _obj, part = _read_ref_or_child_node(graph, obj, node, field, cache, max_depth=8)
    return ' '.join(text for _name, text in _texts(graph, part))


# The goods list


def _profit_text(drawn: str) -> str:
    if drawn.upper() == 'N/A':  # the market picked under Profit does not trade these goods
        return _pick('비교할 가격 없음', 'no price to compare')
    amount = _CREDITS_RE.match(drawn)
    if amount is None:
        return drawn
    if amount[1].startswith('-'):
        return _t('손해 {}', 'loss {}', amount[1][1:])
    return _t('이익 {}', 'profit {}', amount[1])


def _demand_text(graph: Any, obj: dict, amount: str, cache: UISessionCache | None) -> str:
    """The demand, or that there is none.

    Goods that the station sells itself have a demand of 1 and no demand icon, which is level 0. Seen for all
    28 of them at one station. A real demand of 1 has the low demand icon, level 1.
    """
    level = None
    for kind in ('int32', 'uint32'):
        level = _read_field_fast(graph, obj, '_supplyDemandLevel', kind, cache) if level is None else level
    if level == 0 and amount == '1':
        return _pick('실수요 없음, 여기서 판매함', 'no real demand, sold here')
    return _t('수요 {}', 'demand {}', amount)


def _mission_text(graph: Any, obj: dict, cache: UISessionCache | None) -> str:
    """How many units the active missions want, which the game itself shows only in the details."""
    data = _read_dynamic_object_strings(graph, obj, '_data', ('info',), cache, objects=True)
    units = None
    if isinstance(data.get('info'), dict):
        units = data['info'].get('missionUnitsRequired')
    elif data.get('info'):
        units = _read_dynamic_object_strings(
            graph, obj, '', ('missionUnitsRequired',), cache, scalars=True, obj_ref=data['info'],
        ).get('missionUnitsRequired')
    if type(units) is int and 0 < units < 100_000:
        return _t('임무에 {} 필요', 'mission needs {}', units)
    return _pick('임무 물품', 'mission goods')


def market_row_texts(graph: Any, node: dict, obj: dict, cache: UISessionCache | None) -> tuple[str, ...]:
    """One row of the goods list with the meaning of each number, or nothing if the row is not as expected."""
    selling = _read_field_fast(graph, obj, '_isSelling', 'boolean', cache)
    drawn = dict(_texts(graph, node, max_nodes=48))
    name, price = drawn.get('labelField'), drawn.get('buySellField')
    if selling is None or not name:
        return ()
    out = [name]
    if price:
        price = _credits(price)
        out.append(_t('판매가 {}', 'sell for {}', price) if selling else _t('구매가 {}', 'buy for {}', price))
    if drawn.get('supplyDemandField'):
        amount = drawn['supplyDemandField']
        out.append(_demand_text(graph, obj, amount, cache) if selling else _t('공급 {}', 'supply {}', amount))
    if drawn.get('averageField'):
        out.append(_profit_text(drawn['averageField']))
    if drawn.get('cargoField', '0') != '0':
        out.append(_t('화물칸에 {}', '{} in cargo', drawn['cargoField']))
    flags = _read_fields_fast(
        graph, obj, tuple((f, 'boolean') for f in ('_isMission', *(row[0] for row in _ROW_FLAGS))), cache)
    careful = bool(selling and flags.get('_isMission') and drawn.get('cargoField', '0') != '0')
    if flags.get('_isMission'):
        out.append(_mission_text(graph, obj, cache))
    if careful:
        out.insert(1, _MISSION_GOODS_WARNING)
    if cache is not None:
        cache.market_careful = name if careful else None  # the window for selling does not know about the mission
    out.extend(_pick(ko, en) for field, ko, en in _ROW_FLAGS if flags.get(field))
    return tuple(out)


def _list_items(graph: Any, list_obj: dict, cache: UISessionCache | None) -> tuple[int, int, bytes] | None:
    """The array behind the goods list as its address, its number of entries and the raw 32-byte entries."""
    provider = _read_plain_ref_ptr(
        graph, list_obj['as3'], list_obj['owner_slot'], list_obj['traits'], '_dataProvider', cache)
    if provider is None or not 0x10000 <= provider[0] < _AS3_USER_LIMIT or provider[0] & 7:
        return None
    owner, slot = provider
    addr = struct.unpack('<Q', graph.io.read(owner + _COLLECTION_SOURCE_OFFSET, 8, slot, owner, _COLLECTION_SOURCE_OFFSET + 8))[0] & ~3
    slot = owner + _COLLECTION_SOURCE_OFFSET
    if not 0x10000 <= addr < _AS3_USER_LIMIT or addr & 7:
        return None
    head = graph.io.read(addr, _AS3_ARRAY_SPAN, slot, addr, _AS3_ARRAY_SPAN)
    length = struct.unpack_from('<I', head, _AS3_ARRAY_LENGTH_OFFSET)[0]
    values = struct.unpack_from('<Q', head, _AS3_ARRAY_VALUES_OFFSET)[0]
    count = struct.unpack_from('<Q', head, _AS3_ARRAY_DENSE_COUNT_OFFSET)[0]
    profile = scaleform_profile_for(graph.io)
    if (profile is None or struct.unpack_from('<Q', head)[0] != graph.base + profile.as3_array_vtable_rva
            or not 0 < count <= length <= _MAX_LIST_ROWS or not 0x10000 <= values < _AS3_USER_LIMIT or values & 7):
        return None
    raw = graph.io.read(values, count * 32, addr + _AS3_ARRAY_VALUES_OFFSET, values, count * 32)
    return values, count, raw


def _headings(graph: Any, list_obj: dict, cache: UISessionCache | None) -> tuple[tuple[int, str], ...]:
    """Place and name token of every category heading in the goods list. Empty when the list can't be read."""
    if getattr(graph, 'io', None) is None or not hasattr(graph, 'ensure_catalog'):
        return tuple((list_obj.get('values') or {}).get('_headings') or ())
    items = _list_items(graph, list_obj, cache)
    if items is None:
        return ()
    values, count, raw = items
    kept = getattr(cache, 'market_headings', None)
    if kept is not None and kept[0] == raw:
        return kept[1]
    rows = []
    for i in range(count):
        flags = struct.unpack_from('<I', raw, i * 32)[0]
        ptr = struct.unpack_from('<Q', raw, i * 32 + 16)[0]
        if (flags & 0x1F) != _VALUE_KIND_OBJECT or flags & 0x200 or not 0x10000 <= ptr < _AS3_USER_LIMIT or ptr & 7:
            return ()
        rows.append((ptr, values + i * 32 + 16))
    heads = _read_many_chunked(graph.io, tuple((p, 0x38, s, p, 0x38) for p, s in rows))
    tables = [struct.unpack_from('<Q', head, 0x30)[0] for head in heads]
    profile = scaleform_profile_for(graph.io)
    if profile is None or any(struct.unpack_from('<Q', head)[0] != graph.base + profile.as3_dynamic_object_vtable_rva for head in heads) \
            or any(not 0x10000 <= t < _AS3_USER_LIMIT or t & 7 for t in tables):
        return ()
    sizes = _read_many_chunked(graph.io, tuple((t, 64, p + 0x30, t, 64) for t, (p, _s) in zip(tables, rows)))
    found = []
    for i, size in enumerate(sizes):
        if struct.unpack_from('<I', size, 8)[0] > _HEADING_MAX_VALUES:
            continue
        token = _read_dynamic_object_strings(
            graph, list_obj, '', ('categoryName',), cache, obj_ref=rows[i], raw_text=True).get('categoryName')
        if not token:
            return ()
        found.append((i, token))
    if cache is not None:
        cache.market_headings = (raw, tuple(found))
    return tuple(found)


def _category_name(token: str, cache: UISessionCache | None) -> str:
    """The game's own name for a category once the details have shown it, and until then its token in words."""
    names = getattr(cache, 'market_categories', None) or {}
    if token in names:
        return names[token]
    words = token.strip('$;')
    if token.casefold().startswith(_CATEGORY_PREFIX):
        words = token[len(_CATEGORY_PREFIX):].strip(';')
    words = words.replace('_', ' ').strip()
    return words[:1].upper() + words[1:]


def market_row_place(
    graph: Any, obj: dict, ancestors: tuple[tuple[dict, str | None], ...], index: int | None,
    cache: UISessionCache | None,
) -> tuple[str, str, int] | None:
    """Category token, category name and place among the goods, not counting the headings above.

    ``index`` is the focus of the list. While the focus moves it can already belong to the next row, so
    the place that the row itself holds is used when there is one.
    """
    own = _read_dynamic_object_strings(graph, obj, '_data', ('id',), cache, scalars=True).get('id')
    if type(own) is int and 0 <= own < _MAX_LIST_ROWS:
        index = own
    box = _find_ancestor(ancestors, classes=('MarketItemsContainer',))
    if box is None or type(index) is not int or index < 0:
        return None
    list_obj, _node = _read_ref_or_child_node(graph, _safe_from_display(graph, box[0]), box[0], 'marketList', cache)
    try:
        above = [h for h in _headings(graph, list_obj, cache) if h[0] < index] if list_obj is not None else []
    except _LIVE_ERRORS:
        raise
    except Exception:
        return None
    if not above:
        return None
    token = above[-1][1]
    return token, _category_name(token, cache), index - len(above)


# Stations that buy or sell the goods


def _place_line(graph: Any, node: dict, obj: dict, sells: bool, cache: UISessionCache | None) -> str:
    drawn = dict(_texts(graph, node, max_nodes=48))
    place = drawn.get('labelField')
    if not place:
        return ''
    out, found = [place], _PLACE_RE.match(place)
    if found:
        near = not found[2].strip('0.,')
        out = [found[1], _pick('현재 성계', 'this system') if near else _t('{} 광년', '{} light years', found[2])]
    if drawn.get('marketField'):
        out.append(drawn['marketField'])
    if _read_field_fast(graph, obj, '_isPlanetMarket', 'boolean', cache):
        out.append(_pick('행성 표면', 'on a planet'))
    if drawn.get('valueLabelField'):
        price = _credits(drawn['valueLabelField'])
        out.append(_t('판매가 {}', 'costs {}', price) if sells else _t('매입가 {}', 'pays {}', price))
    return ', '.join(out)


def _place_lines(
    graph: Any, owner: dict, node: dict | None, label: str, field: str, sells: bool, cache: UISessionCache | None,
) -> list[str]:
    """The stations of one list in screen order, each starting with the heading above the list."""
    list_obj, list_node = _read_ref_or_child_node(graph, owner, node, field, cache, max_depth=8)
    if list_obj is None or list_node is None:
        return []
    heading = _part_text(graph, owner, node, label, cache).rstrip(' :')
    rows = _find_class(graph, list_node, 'LocationItem', cache, depth=3)
    order = _renderer_order(graph, list_obj, cache)
    if order is not None:
        by_script = {obj['as3']: (part, obj) for part, obj in rows}
        if set(by_script) <= set(order):
            rows = [by_script[ptr] for ptr in order if ptr in by_script]
    lines = (_place_line(graph, part, obj, sells, cache) for part, obj in rows)
    return [f'{heading} {line}'.strip() for line in lines if line]


def _mission_line(graph: Any, owner: dict, node: dict | None, cache: UISessionCache | None) -> str:
    """'Active missions require this commodity, Total Units Needed: 2, (0 in cargo)' in reading order."""
    note, part = _read_ref_or_child_node(graph, owner, node, 'missionNotification', cache, max_depth=8)
    if note is None and part is None:
        return ''
    needed = _part_text(graph, note, part, 'neededLabel', cache)
    held = _part_text(graph, note, part, 'inCargoLabel', cache)
    out = []
    for text in (text for _name, text in _texts(graph, part, max_nodes=32)):
        if text not in (needed, held):
            out.append(f'{text} {needed}' if needed and text.endswith(':') else text)
    if held:
        out.append(held.strip('()'))
    return ', '.join(out)


# The details beside the list


def _details_lines(graph: Any, info: dict, node: dict, cache: UISessionCache | None) -> tuple[str, ...]:
    general, part = _read_ref_or_child_node(graph, info, node, 'generalMarketInfo', cache, max_depth=8)
    if general is None or part is None:
        return ()
    lines = [_mission_line(graph, general, part, cache)]
    lines += _place_lines(graph, general, part, 'producedLabel', 'producedList', True, cache)
    lines += _place_lines(graph, general, part, 'consumedLabel', 'consumedList', False, cache)
    lines += [_part_text(graph, general, part, field, cache) for field in ('demandInfo', 'warningInfo', 'rareInfo')]
    _obj, average = _read_ref_or_child_node(graph, general, part, 'profitItem', cache, max_depth=8)
    pair = dict(_texts(graph, average))
    texts = [text for _name, text in _texts(graph, average)]
    if len(pair) == 1 and len(texts) == 2:  # both parts are called textField
        amount = next((t for t in texts if _CREDITS_RE.match(t)), None)
        if amount:
            lines.append(f'{next(t for t in texts if t != amount)}: {_credits(amount)}')
    lines.append(_part_text(graph, general, part, 'description', cache))
    return tuple(line for line in lines if line)


def _market_info(
    graph: Any, ancestors: tuple[tuple[dict, str | None], ...], cache: UISessionCache | None,
) -> tuple[dict, dict] | None:
    found = _find_ancestor(ancestors, classes=('MarketInfoContainer',))
    if found is not None:
        obj = _safe_from_display(graph, found[0])
        return (obj, found[0]) if obj is not None else None
    content = _find_ancestor(ancestors, classes=('Content',))
    if content is None:
        return None
    obj, node = _read_ref_or_child_node(
        graph, _safe_from_display(graph, content[0]), content[0], 'marketInfo', cache, max_depth=8)
    return (obj, node) if obj is not None and node is not None else None


def market_details_lines(
    graph: Any, ancestors: tuple[tuple[dict, str | None], ...], cache: UISessionCache | None,
    *, name: str | None = None, token: str | None = None,
) -> tuple[str, ...]:
    """The details beside the list, one fact a line.

    ``name`` is the focused row, or None with the focus in the details. The first reading of a new row
    returns nothing, so its line is spoken without waiting, and the details count only once they show
    the same goods.
    """
    kept, now = getattr(cache, 'market_details', None), time.monotonic()
    if name is not None:
        if cache is not None and (kept is None or kept[0] != name):
            cache.market_details = (name, now - _SETTLED_SECONDS, (), False)
            return ()
        if kept is not None and 0 <= now - kept[1] < (_SETTLED_SECONDS if kept[3] else _SCAN_SECONDS):
            return kept[2]
    info = _market_info(graph, ancestors, cache)
    if info is None:
        return ()
    shown = _part_text(graph, *info, 'itemLabel', cache)
    if name is not None and shown.casefold() != name.casefold():
        return ()
    if name is None and kept is not None and kept[0] == shown and kept[2] and 0 <= now - kept[1] < _SCAN_SECONDS:
        return kept[2]
    if token and cache is not None and token not in cache.market_categories:
        category = _part_text(graph, *info, 'categoryLabel', cache)
        if category:
            cache.market_categories[token] = category
    try:
        lines = _details_lines(graph, *info, cache)
    except _LIVE_ERRORS:
        raise
    except Exception:
        lines = ()  # the row is still spoken without its details
    if cache is not None:
        settled = kept is not None and kept[0] == shown and bool(lines) and kept[2] == lines
        cache.market_details = (shown, now, lines, settled)
    return lines


def spoken_details(lines: tuple[str, ...]) -> tuple[str, ...]:
    """What to say on entering the details. The long description waits for Left Alt and the arrows."""
    return tuple(line for line in lines if len(line) <= _LONG_LINE)


# The window for buying and selling


def _popup_lines(
    graph: Any, popup: dict, node: dict, data: tuple[dict | None, dict | None], title: str, cache: UISessionCache | None,
) -> tuple[str, ...]:
    kept, now = getattr(cache, 'market_popup', None), time.monotonic()
    if kept is not None and kept[0] == title and 0 <= now - kept[1] < 1.0:
        return kept[2]
    lines = [title]
    if data[0] is not None or data[1] is not None:
        lines.append(_mission_line(graph, *data, cache))
    _cargo, cargo = _read_ref_or_child_node(graph, popup, node, 'cargoInfo', cache, max_depth=8)
    texts = [text for _name, text in _texts(graph, cargo, max_nodes=48)]
    # The labels are drawn before their values, so the shape of the value says which is which.
    for wanted in (_CREDITS_RE, _AMOUNT_RE):
        value = next((t for t in texts if wanted.match(t)), None)
        if value and wanted is _CREDITS_RE:
            lines.append(_t('잔액 {}', 'Balance {}', _credits(value)))
        elif value:
            lines.append(_t('화물칸 {}', 'Cargo {}', _amount(value)))
    lines += _place_lines(graph, popup, node, 'producedByLabel', 'producedByList', True, cache)
    lines += _place_lines(graph, popup, node, 'consumedByLabel', 'consumedByList', False, cache)
    out = tuple(line for line in lines if line)
    if cache is not None:
        cache.market_popup = (title, now, out)
    return out


def _amount(text: str) -> str:
    found = _AMOUNT_RE.match(text)
    return _t('{1} 중 {0}', '{} of {}', found[1], found[2]) if found else text


def market_popup_context(
    graph: Any, node: dict, obj: dict, short_cls: str, ancestors: tuple[tuple[dict, str | None], ...],
    texts: tuple[str, ...], cache: UISessionCache | None,
) -> dict[str, Any] | None:
    """What to say in the window for buying and selling, or None outside of it."""
    found = _find_ancestor(ancestors, classes=('BuySellPopup',), names=('buySellPopup',))
    if found is None:
        return None
    popup = _safe_from_display(graph, found[0])
    if popup is None:
        return None
    data = _read_ref_or_child_node(graph, popup, found[0], 'generalBuySellData', cache, max_depth=8)
    goods = _part_text(graph, popup, found[0], 'itemLabel', cache)
    selling = _read_field_fast(graph, popup, '_isBuyingFromMarket', 'boolean', cache) is False
    title = ', '.join(t for t in (
        _part_text(graph, popup, found[0], 'headingLabel', cache),
        goods,
        _MISSION_GOODS_WARNING if selling and goods and goods == getattr(cache, 'market_careful', None) else '',
        _credits(_part_text(graph, *data, 'perItemValue', cache)) if any(data) else '',
    ) if t)
    out: dict[str, Any] = {'popup_label': title or None, 'section_name': None, 'section_label': None}
    if short_cls == 'LocationItem':
        sells = _in_list(graph, node, popup, found[0], 'producedByList', cache)
        line = _place_line(graph, node, obj, sells, cache)
        out['texts'] = (line,) if line else texts
        out['section_name'] = 'market_sellers' if sells else 'market_buyers'
        out['section_label'] = (_pick('판매하는 스테이션', 'Stations that sell it') if sells
                                else _pick('매입하는 스테이션', 'Stations that buy it'))
    elif any(data) and (short_cls in _STEPPER_CLASSES or _is_trade_button(graph, node, data, cache)):
        total = _credits(_part_text(graph, *data, 'totalValue', cache))
        # What the sale makes against the price that was paid, such as "862 Cr Profit". At nothing it is only "0 Cr".
        made = _part_text(graph, *data, 'additionalValue', cache) if selling else ''
        made = _credits(made) if _CREDITS_RE.sub('', made).strip() else ''
        if short_cls in _STEPPER_CLASSES:
            out['texts'] = (_pick('수량', 'Amount'), *(_amount(t) for t in texts), total, made)
        else:
            step, stepper = _read_ref_or_child_node(graph, *data, 'stockStepper', cache, max_depth=8)
            shown = _read_numeric_stepper_texts(graph, stepper, step, cache) if stepper is not None else ()
            amount = next((t for t in shown if _AMOUNT_RE.match(t)), '')
            out['texts'] = (*texts, _amount(amount), total, made)
        out['texts'] = tuple(t for t in out['texts'] if t)
    else:
        out['texts'] = texts
    try:
        out['reader_lines'] = _popup_lines(graph, popup, found[0], data, title, cache)
    except _LIVE_ERRORS:
        raise
    except Exception:
        out['reader_lines'] = ()
    return out


def _is_trade_button(graph: Any, node: dict, data: tuple[dict | None, dict | None], cache: UISessionCache | None) -> bool:
    _obj, button = _read_ref_or_child_node(graph, *data, 'buySellButton', cache, max_depth=8)
    return button is not None and button['address'] == node['address']


def _in_list(
    graph: Any, node: dict, popup: dict, popup_node: dict, field: str, cache: UISessionCache | None,
) -> bool:
    _obj, part = _read_ref_or_child_node(graph, popup, popup_node, field, cache, max_depth=8)
    return part is not None and any(
        row['address'] == node['address'] for row, _o in _find_class(graph, part, 'LocationItem', cache, depth=3))
