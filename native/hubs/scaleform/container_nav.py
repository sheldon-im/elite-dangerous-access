"""Generic read-only Scaleform container scroll, sibling, and ancestor-chain bubbling helpers.

Models Scaleform's ``FocusManager.bubbleInputThroughFocusChain()`` fail-open so edge guards
never intercept directional keys when an enclosing ``VMenu``/``VList``/``ScrollPane``/``VBox``/
``HBox`` or opaque container (e.g. ``TreeMenu``, ``VGridList``) can still consume the input.
"""
from __future__ import annotations

import struct
from typing import Any, Callable

from elite_access.native_client import NativeReadError
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform.dom import _safe_from_display
from native.hubs.scaleform.hud.compass_math import _DISPLAY_GEOM_PTR_OFFSET
from native.hubs.scaleform.labels import _short_class_name
from native.hubs.scaleform.memory import (
    _display_node_with_name,
    _read_fields_fast,
    _read_many_chunked,
    _read_references_fast,
    _safe_short_class_name,
)
from native.hubs.scaleform.models import UIReadAborted, UISessionCache
from native.hubs.scaleform.screens._batch import _batch_from_display, _read_string_fields_fast

_LIVE_ERRORS = (NativeReadError, UIReadAborted, PacketAnchorChanged)

_INT_AND_WRAP_SPECS: tuple[tuple[str, str], ...] = (
    # Verified int32 slots from MapUIApp.abc.json (MenuBase / RepeaterBase).
    ('_currScrollPos', 'int32'),
    ('_maxScrollPos', 'int32'),
    ('core.components.abstract:MenuBase::_currScrollPos', 'int32'),
    ('core.components.abstract:MenuBase::_maxScrollPos', 'int32'),
    ('core.components.repeaters.base:RepeaterBase::_currScrollPos', 'int32'),
    ('core.components.repeaters.base:RepeaterBase::_maxScrollPos', 'int32'),
    # Wrap flags.
    ('_wrap', 'boolean'),
    ('core.components.abstract:MenuBase::_wrap', 'boolean'),
    ('core.components.repeaters.base:RepeaterBase::_wrap', 'boolean'),
    ('_wrapFocus', 'boolean'),
)
_NUM_SCROLL_SPECS: tuple[tuple[str, str], ...] = (
    # Number slots (ScrollPane + synthetic/legacy fallback).
    ('_vScroll', 'number'),
    ('_vMaxScroll', 'number'),
    ('_currScrollPos', 'number'),
    ('_maxScrollPos', 'number'),
    ('core.components.abstract:MenuBase::_currScrollPos', 'number'),
    ('core.components.abstract:MenuBase::_maxScrollPos', 'number'),
    ('core.components.repeaters.base:RepeaterBase::_currScrollPos', 'number'),
    ('core.components.repeaters.base:RepeaterBase::_maxScrollPos', 'number'),
)

_INT_SCROLL_PAIRS: tuple[tuple[str, str], ...] = (
    ('_currScrollPos', '_maxScrollPos'),
    ('core.components.abstract:MenuBase::_currScrollPos', 'core.components.abstract:MenuBase::_maxScrollPos'),
    ('core.components.repeaters.base:RepeaterBase::_currScrollPos', 'core.components.repeaters.base:RepeaterBase::_maxScrollPos'),
)
_NUM_SCROLL_PAIRS: tuple[tuple[str, str], ...] = (
    ('_vScroll', '_vMaxScroll'),
    ('_currScrollPos', '_maxScrollPos'),
    ('core.components.abstract:MenuBase::_currScrollPos', 'core.components.abstract:MenuBase::_maxScrollPos'),
    ('core.components.repeaters.base:RepeaterBase::_currScrollPos', 'core.components.repeaters.base:RepeaterBase::_maxScrollPos'),
)
_WRAP_KEYS: tuple[str, ...] = (
    '_wrap',
    'core.components.abstract:MenuBase::_wrap',
    'core.components.repeaters.base:RepeaterBase::_wrap',
    '_wrapFocus',
)

_NON_FOCUSABLE_NAMES: frozenset[str] = frozenset({
    'backgroundIconAsset', 'background', 'backgroundFrame', 'gradient',
    'hitBox', 'vScrollbar', 'hScrollbar', 'track', 'thumb', 'arrow',
    'emptyState', 'lhsHeader', 'rhsHeader', 'divider',
    'jumpRangeLabels', 'localLabel', 'destinationLabel',
})
_NON_FOCUSABLE_CLASSES: frozenset[str] = frozenset({
    'LHSHeaderDetails', 'RHSHeaderDetails', 'Label', 'TextArea',
    'HRule', 'VRule', 'Spacer', 'EmptyState', 'Divider', 'Image', 'Icon',
    'Asset', 'RectangleShape',
})
_RAW_SPRITE_CLASSES: frozenset[str] = frozenset({'', 'Sprite', 'MovieClip'})
_NON_FOCUSABLE_SUFFIXES: tuple[str, ...] = (
    'Skin', 'Shape', 'Asset', 'HeaderDetails', 'Rule', 'Spacer',
    'ScrollBar', 'Scrollbar', 'Divider',
)

_LAYOUT_CONTAINER_CLASSES: frozenset[str] = frozenset({
    'VBox', 'HBox', 'Box', 'Container', 'Canvas', 'ScrollPane',
    'AutoHeightScrollPaneWrapper', 'DataPane', 'VDataPane', 'HDataPane',
    'RadioButtonGroup', 'ViewStack', 'VMenu', 'VList', 'MapUIVList',
    'VGridList', 'VGridList2', 'HGridList', 'GridList', 'Grid', 'TreeMenu',
    'VWrapBox', 'HWrapBox', 'VWrapDataPane', 'HWrapDataPane',
    'MenuButtonsAndPanelListComponent', 'MenuButtonListComponent',
})
_OPAQUE_FAIL_OPEN_CLASSES: frozenset[str] = frozenset({
    'TreeMenu', 'VGridList', 'VGridList2', 'HGridList', 'GridList', 'Grid',
    'VWrapBox', 'HWrapBox', 'VWrapDataPane', 'HWrapDataPane',
    'ComboBox', 'ComboBoxItemRenderer',
})
_GRID_OR_HORIZONTAL_OPAQUE: frozenset[str] = frozenset({
    'VGridList', 'VGridList2', 'HGridList', 'GridList', 'Grid',
    'HWrapBox', 'HWrapDataPane',
})
_PASSTHROUGH_CLASSES: frozenset[str] = frozenset({
    '', 'ViewStack', 'Canvas', 'Container', 'MovieClip', 'Sprite',
    'UIComponent', 'FocusScope',
})
_VERTICAL_BOX_CLASSES: frozenset[str] = frozenset({
    'VBox', 'RadioButtonGroup', 'MenuButtonListComponent',
})
_HORIZONTAL_BOX_CLASSES: frozenset[str] = frozenset({
    'HBox', 'HDataPane', 'MenuButtonsAndPanelListComponent',
})
_SCROLL_CONTAINER_CLASSES: frozenset[str] = frozenset({
    'ScrollPane', 'AutoHeightScrollPaneWrapper', 'DataPane', 'VDataPane',
})
_ANON_WRAPPER_NAMES: frozenset[str] = frozenset({
    '_itemRendererContainer', '_content', 'content',
})
_DEFAULT_LIST_NODE_NAMES: frozenset[str] = frozenset({
    'buttonsList', 'menuButtonsList', 'bookmarkList', 'searchResultsList',
})
_DEFAULT_LIST_SHORT_CLASSES: frozenset[str] = frozenset({
    'VList', 'VMenu', 'MapUIVList',
})


def _safe_children(graph: DiscoveryPacket, node: dict | None) -> list[dict]:
    if node is None or node.get('kind') != 'container':
        return []
    try:
        return list(graph.menu.children(node))
    except _LIVE_ERRORS:
        raise
    except Exception:
        return []


def read_container_scroll_and_wrap(
    graph: DiscoveryPacket,
    obj: dict | None,
    cache: UISessionCache | None,
) -> dict[str, Any]:
    """Read int32/number scroll ranges and wrap flags from a Scaleform container in one batch."""
    result: dict[str, Any] = {
        'can_scroll_up': False,
        'can_scroll_down': False,
        'wraps': False,
        'curr_scroll': None,
        'max_scroll': None,
        'is_scrollable': False,
    }
    if obj is None:
        return result
    vals = _read_fields_fast(graph, obj, _INT_AND_WRAP_SPECS, cache)
    result['wraps'] = any(vals.get(k) is True for k in _WRAP_KEYS)

    # Prefer exact int32 pairs (MenuBase / RepeaterBase in MapUIApp.abc.json).
    for cur_k, max_k in _INT_SCROLL_PAIRS:
        cur_v = vals.get(cur_k)
        max_v = vals.get(max_k)
        if isinstance(max_v, int) and not isinstance(max_v, bool) and isinstance(cur_v, int) and not isinstance(cur_v, bool):
            result['curr_scroll'] = cur_v
            result['max_scroll'] = max_v
            result['is_scrollable'] = max_v > 0
            result['can_scroll_up'] = cur_v > 0
            result['can_scroll_down'] = max_v > 0 and cur_v < max_v
            return result

    # Fall back to number pairs (ScrollPane._vScroll/_vMaxScroll or synthetic fixtures)
    # in a separate call so _read_fields_fast never overwrites int32 entries sharing the same name.
    num_vals = _read_fields_fast(graph, obj, _NUM_SCROLL_SPECS, cache)
    for cur_k, max_k in _NUM_SCROLL_PAIRS:
        cur_v = num_vals.get(cur_k)
        max_v = num_vals.get(max_k)
        if (
            isinstance(max_v, (int, float))
            and not isinstance(max_v, bool)
            and isinstance(cur_v, (int, float))
            and not isinstance(cur_v, bool)
        ):
            result['curr_scroll'] = cur_v
            result['max_scroll'] = max_v
            result['is_scrollable'] = max_v > 0
            result['can_scroll_up'] = cur_v > 1.0
            result['can_scroll_down'] = max_v > 0 and cur_v < max_v - 1.0
            return result

    return result


def is_node_visually_bottom(
    graph: DiscoveryPacket,
    node: dict,
    items: list[dict],
) -> bool:
    """Return True iff *node* is the bottom-most visible row among *items* (fails open on live read error)."""
    node_addr = node.get('address')
    if not items or type(node_addr) is not int:
        return False
    if len(items) == 1:
        return items[0].get('address') == node_addr
    if not any(ch.get('address') == node_addr for ch in items):
        return False

    io = getattr(graph, 'io', None)
    if io is None:
        # Pure synthetic unit-test graph with no memory reader.
        return items[-1].get('address') == node_addr
    try:
        gptr_reqs = tuple(
            (ch['address'] + _DISPLAY_GEOM_PTR_OFFSET, 8, ch['owner_slot'], ch['address'], 0xe8)
            for ch in items
        )
        gptr_raws = _read_many_chunked(io, gptr_reqs)
        gptrs = [struct.unpack('<Q', raw)[0] for raw in gptr_raws]
        if any(gp and (gp & 7) for gp in gptrs):
            return False
        nz_pairs = [(ch, gp) for ch, gp in zip(items, gptrs) if gp]
        if not nz_pairs:
            return False
        xy_reqs = tuple(
            (gp, 8, ch['address'] + _DISPLAY_GEOM_PTR_OFFSET, gp, 0x18)
            for ch, gp in nz_pairs
        )
        xy_raws = _read_many_chunked(io, xy_reqs)
        y_by_addr: dict[int, int] = {ch['address']: 0 for ch, gp in zip(items, gptrs) if not gp}
        for (ch, _gp), raw in zip(nz_pairs, xy_raws):
            y_by_addr[ch['address']] = struct.unpack('<2i', raw)[1]
    except _LIVE_ERRORS:
        raise
    except Exception:
        return False

    target_y = y_by_addr.get(node_addr)
    if target_y is None:
        return False
    y_vals = y_by_addr.values()
    max_y = max(y_vals)
    if max_y == min(y_vals):
        return False
    return target_y >= max_y


def _visible_list_item_containers(
    graph: DiscoveryPacket,
    list_node: dict,
    *,
    cap: int = 64,
) -> list[dict]:
    def _filter(nodes: list[dict]) -> list[dict]:
        return [
            ch for ch in nodes
            if ch.get('kind') == 'container'
            and ch.get('own_visible') is not False
            and (ch.get('name') or '') not in _NON_FOCUSABLE_NAMES
        ]

    raw = _filter(_safe_children(graph, list_node))
    if len(raw) == 1 and (raw[0].get('name') or '') in _ANON_WRAPPER_NAMES:
        inner = _filter(_safe_children(graph, raw[0]))
        if inner:
            raw = inner
    elif len(raw) <= 2:
        for cand in raw:
            if (cand.get('name') or '') in _ANON_WRAPPER_NAMES:
                inner = _filter(_safe_children(graph, cand))
                if inner:
                    raw = inner
                    break
    return raw[:cap]


def _sibling_is_focusable(
    graph: DiscoveryPacket,
    ch: dict,
    ch_obj: dict | None,
    cache: UISessionCache | None,
    *,
    is_mbpl: bool = False,
    viewstack_active_fn: Callable[..., tuple[dict | None, dict | None]] | None = None,
) -> bool:
    name = ch.get('name') or ''
    if name in _NON_FOCUSABLE_NAMES or ch_obj is None:
        return False
    short = _safe_short_class_name(graph, ch_obj, cache)
    if not short:
        return False
    if short in _NON_FOCUSABLE_CLASSES or short.endswith(_NON_FOCUSABLE_SUFFIXES):
        return False
    if is_mbpl and (name == 'panelsViewStack' or short == 'ViewStack') and callable(viewstack_active_fn):
        p_obj, p_node = viewstack_active_fn(graph, ch_obj, ch, cache)
        return (p_obj is not None) or (p_node is not None)
    is_layout = short in _LAYOUT_CONTAINER_CLASSES
    specs: tuple[tuple[str, str], ...] = (
        (('_focusable', 'boolean'),) if is_layout else (('_enabled', 'boolean'), ('_focusable', 'boolean'))
    )
    svals = _read_fields_fast(graph, ch_obj, specs, cache)
    if svals.get('_focusable') is False:
        return False
    if not is_layout and svals.get('_enabled') is False:
        return False
    return True


def find_focusable_sibling_neighbors(
    graph: DiscoveryPacket,
    container_node: dict | None,
    branch_addrs: int | frozenset[int] | set[int],
    cache: UISessionCache | None,
    *,
    container_obj: dict | None = None,
    direct_wrapper_node: dict | None = None,
    is_mbpl: bool = False,
    viewstack_active_fn: Callable[..., tuple[dict | None, dict | None]] | None = None,
) -> tuple[bool, bool, bool]:
    """Return ``(has_prev_focusable, has_next_focusable, verified)`` for *branch_addrs* inside *container_node*."""
    target_addrs = (
        {branch_addrs}
        if type(branch_addrs) is int
        else {a for a in branch_addrs if type(a) is int}
    )
    if container_node is None or not target_addrs:
        return True, True, False

    def _vis_containers(parent: dict) -> list[dict]:
        return [
            ch for ch in _safe_children(graph, parent)
            if ch.get('kind') == 'container' and ch.get('own_visible') is not False
        ]

    kids: list[dict] | None = None
    # 1. Fast path: intermediate raw Sprite directly under container_node in ancestors (Container._content).
    if direct_wrapper_node is not None:
        wrap_kids = _vis_containers(direct_wrapper_node)
        if any(ch.get('address') in target_addrs for ch in wrap_kids):
            kids = wrap_kids

    # 2. AS3 Container._content slot path.
    if kids is None and container_obj is not None:
        try:
            c_refs = _read_references_fast(
                graph, container_obj, ('_content', 'core.components:Container::_content'), cache,
            )
        except _LIVE_ERRORS:
            raise
        except Exception:
            c_refs = {}
        for fld in ('_content', 'core.components:Container::_content'):
            c_ref = c_refs.get(fld)
            c_disp = c_ref.get('display') if isinstance(c_ref, dict) else None
            if type(c_disp) is int and c_disp in graph.nodes:
                c_kids = _vis_containers(_display_node_with_name(graph, c_disp, path=[]))
                if any(ch.get('address') in target_addrs for ch in c_kids):
                    kids = c_kids
                    break

    # 3. Direct children + single-hop anonymous-wrapper fallback.
    if kids is None:
        raw_kids = _vis_containers(container_node)
        matched = next((ch for ch in raw_kids if ch.get('address') in target_addrs), None)
        if matched is not None:
            mname = matched.get('name') or ''
            is_wrap = mname in _ANON_WRAPPER_NAMES or (
                len(target_addrs) > 1
                and _safe_short_class_name(graph, _safe_from_display(graph, matched), cache) in _RAW_SPRITE_CLASSES
            )
            if is_wrap:
                sub = _vis_containers(matched)
                if any(ch.get('address') in target_addrs for ch in sub):
                    kids = sub
            if kids is None:
                kids = raw_kids
        else:
            for cand in raw_kids[:4]:
                cname = cand.get('name') or ''
                if cname in _ANON_WRAPPER_NAMES or not cname:
                    sub = _vis_containers(cand)
                    if any(ch.get('address') in target_addrs for ch in sub):
                        kids = sub
                        break
        if kids is None:
            return True, True, False

    pos = next((i for i, ch in enumerate(kids) if ch.get('address') in target_addrs), None)
    if pos is None:
        return True, True, False

    others = [ch for i, ch in enumerate(kids) if i != pos]
    objs = _batch_from_display(graph, others) if others else []
    obj_by_addr = {ch['address']: obj for ch, obj in zip(others, objs)}

    has_prev = False
    for ch in reversed(kids[:pos]):
        if _sibling_is_focusable(
            graph, ch, obj_by_addr.get(ch['address']), cache,
            is_mbpl=is_mbpl, viewstack_active_fn=viewstack_active_fn,
        ):
            has_prev = True
            break

    has_next = False
    for ch in kids[pos + 1:]:
        if _sibling_is_focusable(
            graph, ch, obj_by_addr.get(ch['address']), cache,
            is_mbpl=is_mbpl, viewstack_active_fn=viewstack_active_fn,
        ):
            has_next = True
            break

    return has_prev, has_next, True


def read_list_boundary_info(
    graph: DiscoveryPacket,
    node: dict,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    focused_index: int | None,
    cache: UISessionCache | None,
    *,
    list_node_names: frozenset[str] = _DEFAULT_LIST_NODE_NAMES,
    list_short_classes: frozenset[str] = _DEFAULT_LIST_SHORT_CLASSES,
    target_list_node: dict | None = None,
) -> tuple[int | None, int | None, bool, bool, bool]:
    """Return ``(item_index, item_count, at_top, at_bottom, wraps)`` with int32 scroll & visual-Y checks."""
    list_node = target_list_node
    if list_node is None:
        node_name = node.get('name') or ''
        if node_name in list_node_names or short_cls in list_short_classes:
            list_node = node
        else:
            for anc_node, anc_cls in reversed(ancestors):
                anc_nm = anc_node.get('name') or ''
                anc_short = _short_class_name(anc_cls)
                if anc_nm in list_node_names or anc_short in list_short_classes:
                    list_node = anc_node
                    break
    if list_node is None:
        return None, None, False, False, False

    list_obj = _safe_from_display(graph, list_node)
    items: list[dict] = []
    node_addr = node.get('address')
    list_addr = list_node.get('address')

    # Priority A: live immediate parent of focused item (avoids miscounting VList chrome wrappers).
    if node_addr != list_addr and ancestors:
        imm_parent = ancestors[-1][0]
        raw_kids = [
            ch for ch in _safe_children(graph, imm_parent)
            if ch.get('kind') == 'container'
            and ch.get('own_visible') is not False
            and (ch.get('name') or '') not in _NON_FOCUSABLE_NAMES
        ]
        if any(ch.get('address') == node_addr for ch in raw_kids):
            if imm_parent.get('address') == list_addr and len(raw_kids) <= 24:
                other_kids = [ch for ch in raw_kids if ch.get('address') != node_addr]
                other_objs = _batch_from_display(graph, other_kids) if other_kids else []
                obj_map = {ch['address']: obj for ch, obj in zip(other_kids, other_objs)}
                items = [
                    ch for ch in raw_kids
                    if ch.get('address') == node_addr
                    or _safe_short_class_name(graph, obj_map.get(ch['address']), cache) in ('', short_cls)
                ][:64]
            else:
                items = raw_kids[:64]

    # Priority B: AS3 renderer-container slot on VList/MenuBase/DataPane.
    if not items and list_obj is not None:
        slot_names = (
            'core.components.abstract:MenuBase::_itemRendererContainer',
            '_itemRendererContainer',
            'core.components:DataPane::_rendererContainer',
            '_rendererContainer',
        )
        try:
            r_refs = _read_references_fast(graph, list_obj, slot_names, cache)
        except _LIVE_ERRORS:
            raise
        except Exception:
            r_refs = {}
        for fld in slot_names:
            r_ref = r_refs.get(fld)
            r_disp = r_ref.get('display') if isinstance(r_ref, dict) else None
            if type(r_disp) is int and r_disp in graph.nodes:
                r_node = _display_node_with_name(graph, r_disp, path=[])
                cand_items = _visible_list_item_containers(graph, r_node, cap=64)
                if cand_items:
                    items = cand_items
                    break

    # Priority C: structural child fallback.
    if not items:
        items = _visible_list_item_containers(graph, list_node, cap=64)

    scroll = read_container_scroll_and_wrap(graph, list_obj, cache)
    item_count: int | None = len(items)
    item_index = focused_index if type(focused_index) is int and focused_index >= 0 else None
    at_top = (item_index == 0) and not scroll['can_scroll_up']

    if scroll['is_scrollable']:
        if scroll['can_scroll_down']:
            at_bottom = False
        elif node_addr == list_addr and item_index is None:
            at_bottom = False
        else:
            at_bottom = is_node_visually_bottom(graph, node, items)
        if item_index is not None and item_count > 0 and item_index >= item_count:
            item_count = None
    elif item_index is not None and item_count > 0 and item_index >= item_count:
        item_count = None
        at_bottom = False
    else:
        at_bottom = (
            item_index is not None
            and item_count is not None
            and 0 < item_count < 64
            and item_index >= item_count - 1
        )
    return item_index, item_count, at_top, at_bottom, bool(scroll['wraps'])


def _check_vdatapane_neighbors(
    graph: DiscoveryPacket,
    vp_node: dict,
    vp_obj: dict | None,
    branch_addrs: set[int],
    cache: UISessionCache | None,
    *,
    checked_addrs: set[int] | None = None,
) -> tuple[bool, bool]:
    """Check whether a VDataPane has focusable group/item siblings above or below *branch_addrs*."""
    rc_node = vp_node
    rc_obj: dict | None = vp_obj
    if vp_obj is not None:
        try:
            r_refs = _read_references_fast(
                graph, vp_obj,
                ('core.components:DataPane::_rendererContainer', '_rendererContainer'),
                cache,
            )
        except _LIVE_ERRORS:
            raise
        except Exception:
            r_refs = {}
        for fld in ('core.components:DataPane::_rendererContainer', '_rendererContainer'):
            r_ref = r_refs.get(fld)
            r_disp = r_ref.get('display') if isinstance(r_ref, dict) else None
            if type(r_disp) is int and r_disp in graph.nodes:
                if checked_addrs is not None and r_disp in checked_addrs:
                    return False, False
                rc_node = _display_node_with_name(graph, r_disp, path=[])
                rc_obj = r_ref
                break
    has_prev, has_next, verified = find_focusable_sibling_neighbors(
        graph, rc_node, branch_addrs, cache, container_obj=rc_obj,
    )
    if not verified:
        return True, True
    return has_prev, has_next


def _analyze_focused_vertical_container(
    graph: DiscoveryPacket,
    node: dict,
    obj: dict | None,
    cache: UISessionCache | None,
) -> tuple[bool, bool, bool]:
    """Return ``(has_up, has_down, reentry_needed)`` when focus sits on a vertical container."""
    if obj is None:
        return True, True, False
    scroll = read_container_scroll_and_wrap(graph, obj, cache)
    wraps = bool(scroll.get('wraps'))

    def _vis_containers(parent: dict) -> list[dict]:
        return [
            ch for ch in _safe_children(graph, parent)
            if ch.get('kind') == 'container' and ch.get('own_visible') is not False
        ]

    kids: list[dict] = []
    mrf_disp: int | None = None
    try:
        refs = _read_references_fast(
            graph,
            obj,
            (
                '_content',
                'core.components:Container::_content',
                '_mostRecentlyFocusedChild',
                'core.components:Container::_mostRecentlyFocusedChild',
            ),
            cache,
        )
    except _LIVE_ERRORS:
        raise
    except Exception:
        refs = {}

    for fld in ('_content', 'core.components:Container::_content'):
        c_ref = refs.get(fld)
        c_disp = c_ref.get('display') if isinstance(c_ref, dict) else None
        if type(c_disp) is int and c_disp in graph.nodes:
            c_kids = _vis_containers(_display_node_with_name(graph, c_disp, path=[]))
            if c_kids:
                kids = c_kids
                break

    if not kids:
        raw_kids = _vis_containers(node)
        if len(raw_kids) == 1 and (raw_kids[0].get('name') or '') in _ANON_WRAPPER_NAMES:
            sub = _vis_containers(raw_kids[0])
            kids = sub if sub else raw_kids
        else:
            kids = raw_kids

    if not kids:
        return True, True, False

    for fld in ('_mostRecentlyFocusedChild', 'core.components:Container::_mostRecentlyFocusedChild'):
        mrf_ref = refs.get(fld)
        cand = mrf_ref.get('display') if isinstance(mrf_ref, dict) else None
        if type(cand) is int and cand > 0:
            mrf_disp = cand
            break

    objs = _batch_from_display(graph, kids)
    focusable_indices: list[int] = []
    for i, (ch, ch_obj) in enumerate(zip(kids, objs)):
        if _sibling_is_focusable(graph, ch, ch_obj, cache):
            focusable_indices.append(i)

    if not focusable_indices:
        return False, False, False

    mrf_idx = (
        next((i for i, ch in enumerate(kids) if ch.get('address') == mrf_disp), None)
        if mrf_disp is not None
        else None
    )
    start_idx = mrf_idx if mrf_idx is not None else 0
    has_down = wraps or any(i > start_idx for i in focusable_indices)
    has_up = wraps or any(i < start_idx for i in focusable_indices)
    reentry_needed = (
        (not has_down)
        and bool(focusable_indices)
        and (mrf_idx is not None or 0 in focusable_indices)
    )
    return has_up, has_down, reentry_needed


def analyze_container_escape(
    graph: DiscoveryPacket,
    node: dict,
    obj: dict | None,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    focused_index: int | None,
    cache: UISessionCache | None,
    *,
    stop_classes: frozenset[str] = frozenset(),
    stop_names: frozenset[str] = frozenset(),
    list_node_names: frozenset[str] = _DEFAULT_LIST_NODE_NAMES,
    list_short_classes: frozenset[str] = _DEFAULT_LIST_SHORT_CLASSES,
    vertical_panel_classes: frozenset[str] = frozenset(),
    viewstack_active_fn: Callable[..., tuple[dict | None, dict | None]] | None = None,
) -> dict[str, Any]:
    """Walk up *ancestors* like ``FocusManager.bubbleInputThroughFocusChain()`` to determine escape flags."""
    consumed_up = False
    consumed_down = False
    consumed_right = False
    item_index: int | None = None
    item_count: int | None = None
    at_top = False
    at_bottom = False
    recorded_list = False
    container_reentry_needed = False

    def _record_list(idx_v: int | None, cnt_v: int | None, top_v: bool, bot_v: bool) -> None:
        nonlocal item_index, item_count, at_top, at_bottom, recorded_list
        if not recorded_list:
            item_index, item_count, at_top, at_bottom = idx_v, cnt_v, top_v, bot_v
            recorded_list = True

    node_name = node.get('name') or ''
    if short_cls in _OPAQUE_FAIL_OPEN_CLASSES:
        consumed_up = True
        consumed_down = True
        if short_cls in _GRID_OR_HORIZONTAL_OPAQUE:
            consumed_right = True
    elif node_name in list_node_names or short_cls in list_short_classes:
        idx_v, cnt_v, top_v, bot_v, wraps_v = read_list_boundary_info(
            graph, node, short_cls, ancestors, focused_index, cache,
            list_node_names=list_node_names,
            list_short_classes=list_short_classes,
            target_list_node=node,
        )
        _record_list(idx_v, cnt_v, top_v, bot_v)
        if wraps_v or not top_v:
            consumed_up = True
        if wraps_v or not bot_v:
            consumed_down = True
    elif (
        short_cls in _VERTICAL_BOX_CLASSES
        or short_cls in vertical_panel_classes
        or short_cls.endswith('ComponentRHS')
    ):
        has_up, has_down, reentry_needed = _analyze_focused_vertical_container(graph, node, obj, cache)
        if has_up:
            consumed_up = True
        if has_down:
            consumed_down = True
        if reentry_needed:
            container_reentry_needed = True
    elif (
        short_cls in _LAYOUT_CONTAINER_CLASSES
        or (short_cls and short_cls in _PASSTHROUGH_CLASSES)
        or node_name == 'panelsViewStack'
    ):
        consumed_up = True
        consumed_down = True
        if short_cls in _HORIZONTAL_BOX_CLASSES:
            consumed_right = True

    checked_addrs: set[int] = set()
    leaf_passthrough_only = True
    for idx in range(len(ancestors) - 1, -1, -1):
        anc_node, anc_cls = ancestors[idx]
        anc_short = _short_class_name(anc_cls)
        anc_name = anc_node.get('name') or ''
        if anc_short in stop_classes or anc_name in stop_names:
            break
        branch_addrs: set[int] = {a[0]['address'] for a in ancestors[idx + 1:]}
        branch_addrs.add(node['address'])
        direct_wrapper_node: dict | None = (
            ancestors[idx + 1][0]
            if idx + 1 < len(ancestors) and _short_class_name(ancestors[idx + 1][1]) in _RAW_SPRITE_CLASSES
            else None
        )
        branch_node = ancestors[idx + 1][0] if idx + 1 < len(ancestors) else node
        branch_cls = _short_class_name(ancestors[idx + 1][1]) if idx + 1 < len(ancestors) else short_cls

        if anc_short in _OPAQUE_FAIL_OPEN_CLASSES:
            consumed_up = True
            consumed_down = True
            if anc_short in _GRID_OR_HORIZONTAL_OPAQUE:
                consumed_right = True
            leaf_passthrough_only = False
        elif anc_short in list_short_classes or anc_name in list_node_names:
            eff_node = node if leaf_passthrough_only else branch_node
            eff_cls = short_cls if leaf_passthrough_only else branch_cls
            eff_anc = ancestors if leaf_passthrough_only else ancestors[:idx + 1]
            idx_v, cnt_v, top_v, bot_v, wraps_v = read_list_boundary_info(
                graph, eff_node, eff_cls, eff_anc, focused_index, cache,
                list_node_names=list_node_names,
                list_short_classes=list_short_classes,
                target_list_node=anc_node,
            )
            _record_list(idx_v, cnt_v, top_v, bot_v)
            if wraps_v or not top_v:
                consumed_up = True
            if wraps_v or not bot_v:
                consumed_down = True
            checked_addrs.add(anc_node['address'])
            leaf_passthrough_only = False
        elif anc_short in _SCROLL_CONTAINER_CLASSES:
            anc_obj = _safe_from_display(graph, anc_node)
            scroll = read_container_scroll_and_wrap(graph, anc_obj, cache)
            if scroll['can_scroll_up']:
                consumed_up = True
            if scroll['can_scroll_down']:
                consumed_down = True
            if anc_short == 'VDataPane' and not (consumed_up and consumed_down):
                has_prev, has_next = _check_vdatapane_neighbors(
                    graph, anc_node, anc_obj, branch_addrs, cache, checked_addrs=checked_addrs,
                )
                if has_prev:
                    consumed_up = True
                if has_next:
                    consumed_down = True
            checked_addrs.add(anc_node['address'])
            leaf_passthrough_only = False
        elif (
            anc_short in _VERTICAL_BOX_CLASSES
            or anc_short in vertical_panel_classes
            or anc_short.endswith('ComponentRHS')
        ):
            anc_obj = _safe_from_display(graph, anc_node)
            if anc_obj is not None:
                scroll = read_container_scroll_and_wrap(graph, anc_obj, cache)
                if scroll['wraps']:
                    consumed_up = True
                    consumed_down = True
            if not (consumed_up and consumed_down):
                has_prev, has_next, _ver = find_focusable_sibling_neighbors(
                    graph, anc_node, branch_addrs, cache,
                    container_obj=anc_obj, direct_wrapper_node=direct_wrapper_node,
                )
                if has_prev:
                    consumed_up = True
                if has_next:
                    consumed_down = True
            checked_addrs.add(anc_node['address'])
            leaf_passthrough_only = False
        elif anc_short in _HORIZONTAL_BOX_CLASSES or anc_name == 'defaultLeftPanel':
            if not consumed_right:
                anc_obj = _safe_from_display(graph, anc_node)
                is_mbpl = (anc_short == 'MenuButtonsAndPanelListComponent')
                _has_prev, has_next, _ver = find_focusable_sibling_neighbors(
                    graph, anc_node, branch_addrs, cache,
                    container_obj=anc_obj, direct_wrapper_node=direct_wrapper_node,
                    is_mbpl=is_mbpl, viewstack_active_fn=viewstack_active_fn,
                )
                if has_next:
                    consumed_right = True
            checked_addrs.add(anc_node['address'])
            leaf_passthrough_only = False
        elif anc_short in _PASSTHROUGH_CLASSES:
            continue
        else:
            anc_obj = _safe_from_display(graph, anc_node)
            direction = ''
            if anc_obj is not None:
                dvals = _read_string_fields_fast(graph, anc_obj, ('_direction',), cache)
                direction = (dvals.get('_direction') or '').strip().lower()
            if direction == 'vertical':
                scroll = read_container_scroll_and_wrap(graph, anc_obj, cache)
                if scroll['wraps']:
                    consumed_up = True
                    consumed_down = True
                if not (consumed_up and consumed_down):
                    has_prev, has_next, _ver = find_focusable_sibling_neighbors(
                        graph, anc_node, branch_addrs, cache,
                        container_obj=anc_obj, direct_wrapper_node=direct_wrapper_node,
                    )
                    if has_prev:
                        consumed_up = True
                    if has_next:
                        consumed_down = True
            elif direction == 'horizontal':
                if not consumed_right:
                    _has_prev, has_next, _ver = find_focusable_sibling_neighbors(
                        graph, anc_node, branch_addrs, cache,
                        container_obj=anc_obj, direct_wrapper_node=direct_wrapper_node,
                    )
                    if has_next:
                        consumed_right = True
            else:
                # Truly unknown container class: strict fail-open so we never clip reachable controls.
                consumed_up = True
                consumed_down = True
            checked_addrs.add(anc_node['address'])
            leaf_passthrough_only = False

    return {
        'can_escape_up': not consumed_up,
        'can_escape_down': not consumed_down,
        'can_escape_right': not consumed_right,
        'container_reentry_needed': container_reentry_needed,
        'item_index': item_index,
        'item_count': item_count,
        'at_top': at_top,
        'at_bottom': at_bottom,
    }
