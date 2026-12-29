"""Read-only MapUIApp focus zone, group, list-boundary, and panel-visibility helpers."""
from __future__ import annotations

from typing import Any

from elite_access.native_client import NativeReadError
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform.container_nav import analyze_container_escape, read_list_boundary_info
from native.hubs.scaleform.dom import _find_ancestor, _safe_from_display
from native.hubs.scaleform.labels import _short_class_name
from native.hubs.scaleform.memory import (
    _display_node_with_name,
    _read_field_fast,
    _read_references_fast,
    _safe_short_class_name,
)
from native.hubs.scaleform.models import UIReadAborted, UISessionCache
from native.hubs.scaleform.screens._batch import _batch_from_display
from native.hubs.scaleform.screens.map_panels import (
    _MAP_LHS_PANEL_CLASSES,
    _MAP_POPUP_CLASSES,
    _find_visible_viewstack_child,
)

_LIST_NODE_NAMES = frozenset({'buttonsList', 'menuButtonsList', 'bookmarkList', 'searchResultsList'})
_LIST_SHORT_CLASSES = frozenset({'VList', 'VMenu', 'MapUIVList'})
_SKIP_CHILD_NAMES = frozenset({
    'backgroundIconAsset', 'background', 'backgroundFrame', 'gradient',
    'hitBox', 'vScrollbar', 'hScrollbar', 'track', 'thumb', 'arrow',
    'emptyState', 'lhsHeader', 'divider',
})
_HORIZONTAL_CLASSES = frozenset({
    'Slider', 'HSlider', 'RangeSlider', 'NumericStepper', 'Stepper',
    'HBox', 'HDataPane', 'HWrapBox',
})
_HORIZONTAL_STOP_CLASSES = frozenset({
    'Content', 'LeftHandPanel', 'RightHandPanel',
    'GMNameSearchComponent', 'MenuButtonsAndPanelListComponent',
    'MenuButtonListComponent', 'VList', 'VMenu', 'MapUIVList',
    'VDataPane', 'DataPane', 'VBox',
}) | _MAP_LHS_PANEL_CLASSES
_HORIZONTAL_STOP_NAMES = frozenset({
    'leftHandPanel', 'rightHandPanel', 'gmNameSearchComponent',
    'panelsViewStack', 'panelsContainer',
    'defaultLeftPanel', 'menuBtnsLevel0', 'menuBtnsLevel1',
    'buttonsList', 'menuButtonsList',
})
_SCROLL_FIELDS = (
    ('_currScrollPos', 'number'),
    ('_maxScrollPos', 'number'),
    ('core.components.abstract:MenuBase::_currScrollPos', 'number'),
    ('core.components.abstract:MenuBase::_maxScrollPos', 'number'),
    ('core.components.repeaters.base:RepeaterBase::_currScrollPos', 'number'),
    ('core.components.repeaters.base:RepeaterBase::_maxScrollPos', 'number'),
    ('_vScroll', 'number'),
    ('_vMaxScroll', 'number'),
)


def _safe_children(graph: DiscoveryPacket, node: dict | None) -> list[dict]:
    if node is None or node.get('kind') != 'container':
        return []
    try:
        return list(graph.menu.children(node))
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return []


def _node_is_visible(graph: DiscoveryPacket, node: dict | None, cache: UISessionCache | None) -> bool:
    if node is None or node.get('own_visible') is False:
        return False
    obj = _safe_from_display(graph, node)
    if obj is not None:
        if obj.get('own_visible') is False:
            return False
        vis = _read_field_fast(graph, obj, 'visible', 'boolean', cache)
        if vis is False:
            return False
    return True


def _resolve_content_node(
    start_node: dict | None,
    ancestors: tuple[tuple[dict, str | None], ...],
) -> dict | None:
    for anc_node, anc_cls in ancestors:
        if _short_class_name(anc_cls) == 'Content':
            return anc_node
    if start_node is not None:
        return start_node
    if ancestors:
        return ancestors[0][0]
    return None


def _read_top_panel_visibility(
    graph: DiscoveryPacket,
    start_node: dict | None,
    cache: UISessionCache | None,
    *,
    ancestors: tuple[tuple[dict, str | None], ...] = (),
) -> tuple[bool, bool]:
    """Return ``(top_search_visible, right_panel_visible)`` from Content AS3 slots or child BFS."""
    content_node = _resolve_content_node(start_node, ancestors)
    if content_node is None:
        return True, False
    top_found = False
    top_vis = True
    rhs_found = False
    rhs_vis = False

    content_obj = _safe_from_display(graph, content_node)
    if content_obj is not None:
        try:
            refs = _read_references_fast(
                graph, content_obj, ('gmNameSearchComponent', 'rightHandPanel'), cache,
            )
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            refs = {}
        top_ref = refs.get('gmNameSearchComponent')
        if top_ref is not None:
            top_found = True
            top_vis = (
                top_ref.get('own_visible') is not False
                and _read_field_fast(graph, top_ref, 'visible', 'boolean', cache) is not False
            )
        rhs_ref = refs.get('rightHandPanel')
        if rhs_ref is not None:
            rhs_found = True
            rhs_vis = (
                rhs_ref.get('own_visible') is not False
                and _read_field_fast(graph, rhs_ref, 'visible', 'boolean', cache) is not False
            )
        if top_found and rhs_found:
            return top_vis, rhs_vis

    queue: list[tuple[dict, int]] = [(content_node, 0)]
    if start_node is not None and start_node.get('address') != content_node.get('address'):
        queue.append((start_node, 0))
    seen: set[int] = set()
    while queue and len(seen) < 48 and not (top_found and rhs_found):
        cur, depth = queue.pop(0)
        addr = cur.get('address')
        if type(addr) is not int or addr in seen:
            continue
        seen.add(addr)
        nm = cur.get('name') or ''
        if nm == 'gmNameSearchComponent' and not top_found:
            top_found = True
            top_vis = _node_is_visible(graph, cur, cache)
            continue
        if nm == 'rightHandPanel' and not rhs_found:
            rhs_found = True
            rhs_vis = _node_is_visible(graph, cur, cache)
            continue
        if depth < 3 and cur.get('kind') == 'container' and cur.get('own_visible') is not False:
            for ch in _safe_children(graph, cur)[:40]:
                if ch.get('address') not in seen:
                    queue.append((ch, depth + 1))
    return top_vis, rhs_vis


def _collect_group_siblings(
    graph: DiscoveryPacket,
    container: dict | None,
    grp_addr: int,
    cache: UISessionCache | None,
) -> list[int]:
    if container is None:
        return []
    candidates = [
        ch for ch in _safe_children(graph, container)[:24]
        if type(ch.get('address')) is int
        and ch.get('kind') == 'container'
        and ch.get('own_visible') is not False
        and (ch.get('name') or '') not in _SKIP_CHILD_NAMES
    ]
    need_obj = [ch for ch in candidates if ch['address'] != grp_addr]
    objs = _batch_from_display(graph, need_obj) if need_obj else []
    obj_by_addr = {ch['address']: obj for ch, obj in zip(need_obj, objs)}
    groups: list[int] = []
    for ch in candidates:
        addr = ch['address']
        if addr == grp_addr or _safe_short_class_name(graph, obj_by_addr.get(addr), cache) == 'MenuButtonListComponent':
            groups.append(addr)
    return groups


def _read_level0_group_info(
    graph: DiscoveryPacket,
    ancestors: tuple[tuple[dict, str | None], ...],
    cache: UISessionCache | None,
) -> tuple[int | None, int | None]:
    """Return ``(group_index, group_count)`` for a button inside ``menuBtnsLevel0``."""
    lvl0_anc = _find_ancestor(ancestors, names=('menuBtnsLevel0',))
    grp_idx: int | None = None
    for idx in range(len(ancestors) - 1, -1, -1):
        if _short_class_name(ancestors[idx][1]) == 'MenuButtonListComponent':
            grp_idx = idx
            break
    if grp_idx is None or lvl0_anc is None:
        return None, None
    grp_addr = ancestors[grp_idx][0].get('address')
    if type(grp_addr) is not int:
        return None, None
    lvl0_node = lvl0_anc[0]

    # Priority A: O(1) direct parent of MenuButtonListComponent in the live ancestor chain.
    if grp_idx > 0:
        direct_groups = _collect_group_siblings(graph, ancestors[grp_idx - 1][0], grp_addr, cache)
        if grp_addr in direct_groups and direct_groups:
            return direct_groups.index(grp_addr), len(direct_groups)

    # Priority B: DataPane._rendererContainer AS3 slot on menuBtnsLevel0.
    lvl0_obj = _safe_from_display(graph, lvl0_node)
    if lvl0_obj is not None:
        try:
            r_refs = _read_references_fast(
                graph, lvl0_obj,
                ('core.components:DataPane::_rendererContainer', '_rendererContainer'),
                cache,
            )
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            r_refs = {}
        for fld in ('core.components:DataPane::_rendererContainer', '_rendererContainer'):
            r_ref = r_refs.get(fld)
            r_disp = r_ref.get('display') if isinstance(r_ref, dict) else None
            if type(r_disp) is int and r_disp in graph.nodes:
                r_node = _display_node_with_name(graph, r_disp, path=[])
                slot_groups = _collect_group_siblings(graph, r_node, grp_addr, cache)
                if grp_addr in slot_groups and slot_groups:
                    return slot_groups.index(grp_addr), len(slot_groups)

    # Priority C: bounded BFS fallback through nested Sprite/DataPane wrappers.
    queue: list[tuple[dict, int]] = [(lvl0_node, 0)]
    seen: set[int] = set()
    groups: list[int] = []
    while queue and len(seen) < 64 and len(groups) < 16:
        cur, depth = queue.pop(0)
        addr = cur.get('address')
        if type(addr) is not int or addr in seen or cur.get('own_visible') is False:
            continue
        seen.add(addr)
        if addr != lvl0_node.get('address') and cur.get('kind') == 'container':
            if addr == grp_addr:
                groups.append(addr)
                continue
            cur_obj = _safe_from_display(graph, cur)
            cur_short = _safe_short_class_name(graph, cur_obj, cache)
            if cur_short == 'MenuButtonListComponent':
                groups.append(addr)
                continue
        if depth < 5 and cur.get('kind') == 'container':
            for ch in _safe_children(graph, cur)[:32]:
                nm = ch.get('name') or ''
                if nm not in _SKIP_CHILD_NAMES and ch.get('own_visible') is not False and ch.get('address') not in seen:
                    queue.append((ch, depth + 1))
    if not groups or grp_addr not in groups:
        return None, None
    return groups.index(grp_addr), len(groups)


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
            and (ch.get('name') or '') not in _SKIP_CHILD_NAMES
        ]

    raw = _filter(_safe_children(graph, list_node))
    # Unwrap VList/DataPane single intermediate renderer container if present.
    if len(raw) == 1 and (raw[0].get('name') or '') in ('_itemRendererContainer', '_content', 'content'):
        inner = _filter(_safe_children(graph, raw[0]))
        if inner:
            raw = inner
    elif len(raw) <= 2:
        for cand in raw:
            if (cand.get('name') or '') in ('_itemRendererContainer', '_content', 'content'):
                inner = _filter(_safe_children(graph, cand))
                if inner:
                    raw = inner
                    break
    return raw[:cap]


def _read_list_boundary_info(
    graph: DiscoveryPacket,
    node: dict,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    focused_index: int | None,
    cache: UISessionCache | None,
) -> tuple[int | None, int | None, bool, bool]:
    """Return ``(item_index, item_count, at_top, at_bottom)`` failing open when uncertain."""
    item_index, item_count, at_top, at_bottom, _wraps = read_list_boundary_info(
        graph, node, short_cls, ancestors, focused_index, cache,
        list_node_names=_LIST_NODE_NAMES,
        list_short_classes=_LIST_SHORT_CLASSES,
    )
    return item_index, item_count, at_top, at_bottom


def _is_horizontal_widget(short_cls: str, ancestors: tuple[tuple[dict, str | None], ...]) -> bool:
    if short_cls in _HORIZONTAL_CLASSES or 'Slider' in short_cls or 'Stepper' in short_cls:
        return True
    for anc_node, anc_cls in reversed(ancestors):
        ashort = _short_class_name(anc_cls)
        aname = anc_node.get('name') or ''
        if ashort in _HORIZONTAL_STOP_CLASSES or aname in _HORIZONTAL_STOP_NAMES:
            break
        if ashort in _HORIZONTAL_CLASSES or 'Slider' in ashort or 'Stepper' in ashort:
            return True
    return False


def extract_map_canvas_context(
    graph: DiscoveryPacket,
    start_node: dict | None,
    cache: UISessionCache | None,
) -> dict[str, Any]:
    """Return zone metadata for MapUIApp 3D map canvas focus fallback."""
    top_vis, rhs_vis = _read_top_panel_visibility(graph, start_node, cache)
    return {
        'zone': 'map_canvas',
        'subzone': None,
        'top_search_visible': top_vis,
        'right_panel_visible': rhs_vis,
        'search_has_results': False,
        'group_index': None,
        'group_count': None,
        'is_top_group': False,
        'is_bottom_group': False,
        'item_index': None,
        'item_count': None,
        'at_top': False,
        'at_bottom': False,
        'is_horizontal_control': False,
        'expanded': None,
        'is_wait_state': False,
        'container_reentry_needed': False,
    }


def extract_map_focus_context(
    graph: DiscoveryPacket,
    start_node: dict | None,
    node: dict,
    obj: dict | None,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    section_name: str | None,
    popup_label: str | None,
    control_name: str | None,
    focused_index: int | None,
    expanded: bool | None,
    cache: UISessionCache | None,
    *,
    is_wait_state: bool = False,
) -> dict[str, Any]:
    """Extract read-only MapUIApp focus zone, group, and list-boundary metadata."""
    top_vis, rhs_vis = _read_top_panel_visibility(graph, start_node, cache, ancestors=ancestors)
    pop_anc = _find_ancestor(ancestors, classes=tuple(_MAP_POPUP_CLASSES))
    if popup_label is not None or pop_anc is not None or short_cls in _MAP_POPUP_CLASSES:
        return {
            'zone': 'popup',
            'subzone': None,
            'top_search_visible': top_vis,
            'right_panel_visible': rhs_vis,
            'search_has_results': False,
            'group_index': None,
            'group_count': None,
            'is_top_group': False,
            'is_bottom_group': False,
            'item_index': None,
            'item_count': None,
            'at_top': False,
            'at_bottom': False,
            'is_horizontal_control': False,
            'expanded': expanded,
            'is_wait_state': bool(is_wait_state),
            'container_reentry_needed': False,
        }

    ctrl_nm = control_name or node.get('name') or ''
    search_anc = _find_ancestor(ancestors, names=('gmNameSearchComponent',), classes=('GMNameSearchComponent',))
    lhp_anc = _find_ancestor(ancestors, names=('leftHandPanel',), classes=('LeftHandPanel',))
    rhp_anc = _find_ancestor(ancestors, names=('rightHandPanel',), classes=('RightHandPanel',))

    zone = 'map_canvas'
    subzone: str | None = None
    search_has_results = False

    if (
        search_anc is not None
        or section_name == 'gmNameSearchComponent'
        or ctrl_nm in ('searchField', 'searchResultsList', 'bonusResultButton', 'nextButton')
    ):
        zone = 'top_search'
        if ctrl_nm in ('searchField', 'nextButton'):
            subzone = 'search_field'
        elif ctrl_nm in ('searchResultsList', 'bonusResultButton') or short_cls == 'SearchResultButton':
            subzone = 'search_results'
        s_node = search_anc[0] if search_anc is not None else None
        s_obj = _safe_from_display(graph, s_node) if s_node is not None else None
        if s_obj is not None:
            has_res = _read_field_fast(graph, s_obj, '_hasResults', 'boolean', cache)
            search_has_results = (has_res is True)
    elif lhp_anc is not None or section_name == 'leftHandPanel':
        if ctrl_nm == 'backButton':
            zone = 'left_back'
            subzone = None
        else:
            zone = 'left_menu'
            if (
                _find_ancestor(ancestors, names=('panelsViewStack', 'bookmarkList')) is not None
                or _find_ancestor(ancestors, classes=tuple(_MAP_LHS_PANEL_CLASSES)) is not None
                or short_cls in _MAP_LHS_PANEL_CLASSES
                or short_cls == 'BookmarkButton'
                or ctrl_nm == 'bookmarkList'
            ):
                subzone = 'left_subpanel'
            elif _find_ancestor(
                ancestors,
                classes=('MenuButtonsAndPanelListComponent',),
                names=('menuButtonsList', 'menuBtnsLevel1'),
            ) is not None:
                subzone = 'left_level1'
            elif _find_ancestor(ancestors, names=('menuBtnsLevel0',)) is not None:
                subzone = 'left_level0'
            else:
                subzone = 'left_other'
    elif rhp_anc is not None or section_name == 'rightHandPanel':
        zone = 'right_panel'
        rhs_vis = True
        if _find_ancestor(ancestors, names=('panelsContainer',)) is not None:
            subzone = 'right_subpanel'
        elif _find_ancestor(ancestors, names=('menuBtnsLevel0',)) is not None:
            subzone = 'right_level0'

    group_index: int | None = None
    group_count: int | None = None
    is_top_group = False
    is_bottom_group = False
    if subzone in ('left_level0', 'right_level0'):
        group_index, group_count = _read_level0_group_info(graph, ancestors, cache)
        if type(group_index) is int and type(group_count) is int and group_count > 0:
            is_top_group = (group_index == 0)
            is_bottom_group = (group_index == group_count - 1)

    esc = analyze_container_escape(
        graph,
        node,
        obj,
        short_cls,
        ancestors,
        focused_index,
        cache,
        stop_classes=frozenset({'LeftHandPanel', 'RightHandPanel', 'GMNameSearchComponent', 'Content'}),
        stop_names=frozenset({'leftHandPanel', 'rightHandPanel', 'gmNameSearchComponent'}),
        list_node_names=_LIST_NODE_NAMES,
        list_short_classes=_LIST_SHORT_CLASSES,
        vertical_panel_classes=_MAP_LHS_PANEL_CLASSES,
        viewstack_active_fn=_find_visible_viewstack_child,
    )
    return {
        'zone': zone,
        'subzone': subzone,
        'top_search_visible': top_vis,
        'right_panel_visible': rhs_vis,
        'search_has_results': search_has_results,
        'group_index': group_index,
        'group_count': group_count,
        'is_top_group': is_top_group,
        'is_bottom_group': is_bottom_group,
        'item_index': esc['item_index'],
        'item_count': esc['item_count'],
        'at_top': esc['at_top'],
        'at_bottom': esc['at_bottom'],
        'can_escape_up': esc['can_escape_up'],
        'can_escape_down': esc['can_escape_down'],
        'can_escape_right': esc['can_escape_right'],
        'is_horizontal_control': _is_horizontal_widget(short_cls, ancestors),
        'expanded': expanded,
        'is_wait_state': bool(is_wait_state),
        'container_reentry_needed': bool(esc.get('container_reentry_needed', False)) and not is_wait_state,
    }


def compute_map_boundary_flags(meta: dict[str, Any] | None) -> tuple[bool, bool, bool]:
    """Return ``(block_up, block_down, block_right)`` to prevent Content.handleInput jumps."""
    if not isinstance(meta, dict) or meta.get('is_wait_state'):
        return False, False, False
    zone = meta.get('zone')
    if zone in ('popup', 'map_canvas', None):
        return False, False, False
    subzone = meta.get('subzone')
    at_top = bool(meta.get('at_top', False))
    at_bottom = bool(meta.get('at_bottom', False))
    is_top_group = bool(meta.get('is_top_group', False))
    is_bottom_group = bool(meta.get('is_bottom_group', False))
    search_has_results = bool(meta.get('search_has_results', False))
    right_panel_visible = bool(meta.get('right_panel_visible', False))
    is_horizontal = bool(meta.get('is_horizontal_control', False))
    expanded = meta.get('expanded')
    eff_escape_up = bool(meta['can_escape_up']) if 'can_escape_up' in meta else at_top
    eff_escape_down = bool(meta['can_escape_down']) if 'can_escape_down' in meta else at_bottom
    eff_escape_right = bool(meta['can_escape_right']) if 'can_escape_right' in meta else True

    block_up = (
        (zone == 'top_search' and subzone == 'search_field')
        or (zone == 'left_menu' and subzone == 'left_level0' and is_top_group and at_top and eff_escape_up)
        or (zone == 'left_menu' and subzone in ('left_level1', 'left_subpanel') and eff_escape_up)
        or (zone == 'right_panel' and eff_escape_up and (subzone != 'right_level0' or is_top_group))
    )
    block_down = (
        (zone == 'top_search' and subzone == 'search_field' and not search_has_results)
        or (zone == 'top_search' and subzone == 'search_results' and (not search_has_results or at_bottom))
        or (zone == 'left_menu' and subzone in ('left_level1', 'left_subpanel') and eff_escape_down)
        or (zone == 'left_back')
        or (zone == 'right_panel' and eff_escape_down and (subzone != 'right_level0' or is_bottom_group))
    )
    block_right = (
        (
            zone == 'left_menu'
            and subzone in ('left_subpanel', 'left_level1', 'left_other')
            and eff_escape_right
            and not right_panel_visible
            and not is_horizontal
        )
        or (
            zone == 'left_menu'
            and subzone == 'left_level0'
            and expanded is not True
            and eff_escape_right
            and not right_panel_visible
            and not is_horizontal
        )
    )
    return block_up, block_down, block_right
