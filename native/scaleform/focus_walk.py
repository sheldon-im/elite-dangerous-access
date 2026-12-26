"""Bounded Scaleform focus-tree walker and child traversal ordering."""
from __future__ import annotations

from typing import Any

from elite_access.native_client import NativeReadError
from native.menu_discovery import DiscoveryPacket
from native.menu_watch_probe import PacketAnchorChanged
from native.scaleform.focus_extract import _extract_focused_node_hit
from native.scaleform.focus_format import _resolve_section_or_popup_with_keys
from native.scaleform.focus_popups import (
    _LINEAR_FOCUS_HANDLER_FIELDS,
    _check_hud_popup_focus,
    _read_module_management_popup_title,
)
from native.scaleform.labels import _short_class_name
from native.scaleform.memory import (
    _cached_class_name,
    _display_node_with_name,
    _read_fields_fast,
    _read_reference_fast,
)
from native.scaleform.models import UIReadAborted, UISessionCache
from native.scaleform.screens.fire_groups import check_fire_group_row_focus
from native.scaleform.screens.widgets import (
    _is_list_item_class,
    _is_non_interactive_chrome,
    _is_outer_layout_wrapper,
    _is_prunable_leaf,
    _peek_active_panel_tab_title,
)


def _order_children_for_walk(
    children: list[dict] | tuple[dict, ...],
    *,
    depth: int,
    focused_index: int | None,
) -> list[dict]:
    """Order container children for fast O(1) list hits while preserving depth-0 overlay Z-order."""
    if depth == 0:
        return list(reversed(children[:64]))
    base = list(children[:256])
    if type(focused_index) is not int or not (0 <= focused_index < len(children)) or len(children) <= 1:
        return base
    # Prioritize the exact _focusedIndex (and immediate neighbors for skin/header offset)
    # before linearly scanning earlier rows (also reaches rows beyond index 47).
    prioritized: list[dict] = []
    seen_addr: set[int] = set()
    for idx in (focused_index, focused_index + 1, focused_index - 1):
        if 0 <= idx < len(children):
            ch = children[idx]
            ch_addr = ch.get('address')
            if ch_addr not in seen_addr:
                seen_addr.add(ch_addr)
                prioritized.append(ch)
    for ch in base:
        ch_addr = ch.get('address')
        if ch_addr not in seen_addr:
            seen_addr.add(ch_addr)
            prioritized.append(ch)
    return prioritized


def _walk_focus_tree(
    graph: DiscoveryPacket,
    node: dict,
    *,
    cache: UISessionCache | None = None,
    root_class: str | None = None,
    depth: int = 0,
    max_depth: int = 28,
    in_focus_scope: bool = False,
    section_name: str | None = None,
    section_label: str | None = None,
    popup_label: str | None = None,
    popup_key: str | None = None,
    focused_index: int | None = None,
    order_index: int | None = None,
    order_ttl: int = 0,
    ancestors: tuple[tuple[dict, str | None], ...] = (),
    visited: set[int] | None = None,
    section_seen: list[tuple[dict, str, str]] | None = None,
    hud_popup_seen: list[dict[str, Any]] | None = None,
    start_node: dict | None = None,
    focus_locked: bool = False,
    focus_locked_above: int | None = None,
) -> dict[str, Any] | None:
    """Walk visible display branches to the active focused control.

    Supports both core.components (_isChildFocused / _mostRecentlyFocusedChild / _isFocused)
    and legacy deprecated.elite.components (VerticleScrollingList / _focusedChild / _focused),
    plus FireGroupSelector focusIndicator detection and icon-only / summary-panel fallbacks.
    """
    if visited is None:
        visited = set()
    if start_node is None and depth == 0:
        start_node = node
    addr = node['address']
    if depth > max_depth or addr in visited or node.get('own_visible') is False:
        return None
    visited.add(addr)
    if node.get('kind') != 'container':
        return None

    node_name = node.get('name')
    cls: str | None = None
    f_self: bool | None = None
    f_child: bool | None = None
    f_idx: int | None = None
    obj: dict | None = None

    try:
        obj = graph.from_display(addr, node['owner_slot'])
        if obj.get('own_visible') is False:
            return None
        cls = _cached_class_name(graph, obj, cache)
        fvals = _read_fields_fast(
            graph, obj,
            (('_isFocused', 'boolean'), ('_focused', 'boolean'),
             ('_isCurrentFocus', 'boolean'),
             ('_infocus', 'boolean'), ('_inFocus', 'boolean'), ('_editing', 'boolean'),
             ('_isChildFocused', 'boolean'), ('_focusedIndex', 'int32')),
            cache,
        )
        f_self = fvals['_isFocused']
        if f_self is None:
            f_self = fvals['_focused']
        if f_self is None:
            f_self = fvals['_isCurrentFocus']
        if f_self is None:
            f_self = fvals['_infocus']
        if f_self is None:
            f_self = fvals['_inFocus']
        if f_self is not True and fvals['_editing'] is True:
            f_self = True
        f_child = fvals['_isChildFocused']
        idx_val = fvals['_focusedIndex']
        if type(idx_val) is int and idx_val >= 0:
            f_idx = idx_val
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        obj = None

    # Prune non-interactive chrome (PanelTab headers, skins, backgrounds, etc.) immediately.
    if f_self is not True and f_child is not True and _is_non_interactive_chrome(cls):
        return None

    _sec_key, new_sec_label, new_popup_key, new_popup_label = _resolve_section_or_popup_with_keys(
        node_name, cls, root_class=root_class,
    )

    # Outer layout wrappers (MainMenuApp components::Content / core.components::VBox)
    # often report _isChildFocused=False even when a nested FocusScope (e.g. Home)
    # has _isChildFocused=True. Prune EVERYTHING else (including panels/lists/buttons)
    # that explicitly reports _isFocused=False and _isChildFocused=False BEFORE peeking tabs.
    will_prune = (
        (f_self is False and f_child is False and (in_focus_scope or not _is_outer_layout_wrapper(cls)))
        or (f_self is False and f_child is None and _is_prunable_leaf(cls))
    )
    if will_prune:
        if new_sec_label is not None and section_seen is not None:
            section_seen.append((node, node_name or _short_class_name(cls), new_sec_label))
        return None

    if new_sec_label is not None:
        live_tab_title = _peek_active_panel_tab_title(
            graph, node, obj, ancestors, cache, root_class=root_class,
        )
        section_name = node_name or _short_class_name(cls)
        section_label = live_tab_title or new_sec_label
        order_index = None
        order_ttl = 0
        if section_seen is not None:
            section_seen.append((node, section_name, section_label))
    if new_popup_label is not None:
        popup_key = new_popup_key
        popup_label = new_popup_label
        order_index = None
        order_ttl = 0
    if f_idx is not None:
        focused_index = f_idx
        order_index = f_idx
        order_ttl = 3
    elif _is_list_item_class(cls):
        order_index = None
        order_ttl = 0

    # Special case: FireGroupRow uses a visible 'focusIndicator' child inside FireGroupSelector.
    short_cls_walk = _short_class_name(cls)
    if short_cls_walk == 'FireGroupRow':
        fg_hit = check_fire_group_row_focus(
            graph, node, cache=cache, ancestors=ancestors,
            section_name=section_name, section_label=section_label,
            popup_label=popup_label, focused_index=focused_index,
        )
        return fg_hit

    # Special case: ListLinearFocusInputHandler containers (HUDPopup, PopUp,
    # ModuleManagementPopup, RefineryBinsPanel, HorizontalScrollingList) track focus
    # via a handler's _focusedItem reference rather than _isFocused.
    if short_cls_walk in _LINEAR_FOCUS_HANDLER_FIELDS and obj is not None:
        hp_hit = _check_hud_popup_focus(
            graph, node, obj, cache=cache,
            section_name=section_name, section_label=section_label,
            popup_label=popup_label,
            is_generic_popup=(popup_label is None or popup_key == 'popup'),
            handler_field=_LINEAR_FOCUS_HANDLER_FIELDS[short_cls_walk],
            short_cls=short_cls_walk,
            root_class=root_class,
            ancestors=ancestors,
            focused_index=focused_index,
            hud_popup_seen=hud_popup_seen,
            focus_locked=focus_locked,
            focus_locked_above=focus_locked_above,
        )
        if hp_hit is not None:
            return hp_hit
        if short_cls_walk == 'HUDPopup':
            return None
        if short_cls_walk == 'ModuleManagementPopup':
            mm_title = _read_module_management_popup_title(graph, node, obj, cache)
            if mm_title:
                popup_label = mm_title

    next_in_scope = in_focus_scope or (f_child is True)
    defer_list_self = (
        f_self is True
        and obj is not None
        and short_cls_walk in (
            'VerticleScrollingList', 'ScrollingList', 'HorizontalScrollingList',
            'HMenu', 'VMenu', 'List',
        )
    )

    if f_self is True and obj is not None and not defer_list_self:
        hit = _extract_focused_node_hit(
            graph, node, obj, cls,
            cache=cache, root_class=root_class,
            section_name=section_name, section_label=section_label,
            popup_label=popup_label, focused_index=focused_index,
            ancestors=ancestors,
            start_node=start_node if root_class == 'MapUIApp' else None,
            focus_locked=focus_locked,
            focus_locked_above=focus_locked_above,
        )
        if hit is not None:
            return hit

    next_ancestors = ancestors + ((node, cls),)
    if node.get('kind') == 'container':
        # Fast path A: core.components FocusScope / container -> jump via _mostRecentlyFocusedChild!
        if obj is not None and f_child is True:
            try:
                mrf = _read_reference_fast(graph, obj, '_mostRecentlyFocusedChild', cache)
                if mrf and mrf.get('display') in graph.nodes:
                    mrf_node = _display_node_with_name(
                        graph, mrf['display'], path=node.get('path', []) + [addr],
                    )
                    hit = _walk_focus_tree(
                        graph, mrf_node, cache=cache, root_class=root_class, depth=depth + 1, max_depth=max_depth,
                        in_focus_scope=True,
                        section_name=section_name, section_label=section_label,
                        popup_label=popup_label, popup_key=popup_key, focused_index=focused_index,
                        order_index=None, order_ttl=0,
                        ancestors=next_ancestors, visited=visited, section_seen=section_seen,
                        hud_popup_seen=hud_popup_seen,
                        start_node=start_node,
                        focus_locked=focus_locked,
                        focus_locked_above=focus_locked_above,
                    )
                    if hit is not None:
                        return hit
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                pass

        # Fast path B: legacy VerticleScrollingList -> follow _focusedChild first if present!
        if obj is not None and cls and 'ScrollingList' in cls:
            try:
                fc_ref = _read_reference_fast(graph, obj, '_focusedChild', cache)
                if fc_ref and fc_ref.get('display') in graph.nodes:
                    fc_node = _display_node_with_name(
                        graph, fc_ref['display'], path=node.get('path', []) + [addr],
                    )
                    hit = _walk_focus_tree(
                        graph, fc_node, cache=cache, root_class=root_class, depth=depth + 1, max_depth=max_depth,
                        in_focus_scope=next_in_scope,
                        section_name=section_name, section_label=section_label,
                        popup_label=popup_label, popup_key=popup_key, focused_index=focused_index,
                        order_index=None, order_ttl=0,
                        ancestors=next_ancestors, visited=visited, section_seen=section_seen,
                        hud_popup_seen=hud_popup_seen,
                        start_node=start_node,
                        focus_locked=focus_locked,
                        focus_locked_above=focus_locked_above,
                    )
                    if hit is not None:
                        return hit
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                pass
        try:
            children = graph.menu.children(node)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            children = ()
        # At depth 0 (root Content), Flash/Scaleform draws overlays/popups (MissionDetailsPanel,
        # InfoPopup, HUDPopup, StationContactPopup) at higher indices on top of background tabs.
        # Walk top-to-bottom Z-order first so active overlays are found before background lists.
        walk_idx = order_index if (order_index is not None and order_ttl > 0) else None
        walk_children = _order_children_for_walk(children, depth=depth, focused_index=walk_idx)
        consumed_index = walk_idx is not None and len(children) > 4 and 0 <= walk_idx < len(children)
        next_order_index = None if (consumed_index or order_ttl <= 1) else order_index
        next_order_ttl = 0 if next_order_index is None else (order_ttl - 1)
        for ch in walk_children:
            hit = _walk_focus_tree(
                graph, ch, cache=cache, root_class=root_class, depth=depth + 1, max_depth=max_depth,
                in_focus_scope=next_in_scope,
                section_name=section_name, section_label=section_label,
                popup_label=popup_label, popup_key=popup_key, focused_index=focused_index,
                order_index=next_order_index, order_ttl=next_order_ttl,
                ancestors=next_ancestors, visited=visited, section_seen=section_seen,
                hud_popup_seen=hud_popup_seen,
                start_node=start_node,
                focus_locked=focus_locked,
                focus_locked_above=focus_locked_above,
            )
            if hit is not None:
                return hit
    if defer_list_self:
        return _extract_focused_node_hit(
            graph, node, obj, cls,
            cache=cache, root_class=root_class,
            section_name=section_name, section_label=section_label,
            popup_label=popup_label, focused_index=focused_index,
            ancestors=ancestors,
            start_node=start_node if root_class == 'MapUIApp' else None,
            focus_locked=focus_locked,
            focus_locked_above=focus_locked_above,
        )
    return None
