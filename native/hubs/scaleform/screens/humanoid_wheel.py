"""Read-only Scaleform HumanoidHUDApp wheel focus reader (AccessWheel & ItemWheel)."""
from __future__ import annotations

from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform._i18n import _pick
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.hubs.scaleform.dom import (
    _display_node_for_ref,
    _read_node_first_text,
    _read_ref_or_child_text,
    _safe_from_display,
)
from native.hubs.scaleform.focus_format import _clean_text_token
from native.hubs.scaleform.hud._fast_root import _batch_fields, _batch_refs
from native.hubs.scaleform.memory import (
    _read_field_fast,
    _read_fields_fast,
    _read_reference_fast,
    _read_string_field_fast,
    _safe_short_class_name,
)
from native.hubs.scaleform.models import UIReadAborted, UISessionCache
from native.hubs.scaleform.screens._batch import _batch_from_display

_WHEEL_CLASS_TO_KIND = {
    'AccessWheel': 'access_wheel',
    'ItemWheel': 'item_wheel',
}
_WHEEL_KIND_TO_CLASS = {
    'access_wheel': 'AccessWheel',
    'item_wheel': 'ItemWheel',
}
_ITEM_WHEEL_SLOT_COUNT = 8
_MAX_HUD_WRAPPERS = 64
_MAX_WRAPPER_CHILDREN = 4


def _read_text_from_ref_or_field(
    graph: DiscoveryPacket,
    ref_obj: dict | None,
    child_field: str | None,
    cache: UISessionCache | None,
) -> str | None:
    """Read visible text from a DisplayObject ref, failing closed when hidden."""
    if ref_obj is None or ref_obj.get('own_visible') is False:
        return None
    node = _display_node_for_ref(graph, ref_obj)
    if node is None or node.get('own_visible') is False:
        return None
    if node.get('kind') == 'text':
        try:
            return _clean_text_token(graph.menu.text(node))
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return None
    if child_field:
        val = _read_ref_or_child_text(graph, ref_obj, node, child_field, cache, max_depth=3)
        cleaned = _clean_text_token(val)
        if cleaned:
            return cleaned
    try:
        return _clean_text_token(_read_node_first_text(graph, node, max_nodes=8))
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None


def _resolve_wheel_node(
    graph: DiscoveryPacket,
    wrapper: dict,
    is_direct: bool,
    child_idx: int | None = None,
) -> dict | None:
    """Return the visible wheel DisplayObject node inside a HUD part wrapper."""
    if wrapper.get('own_visible') is not True:
        return None
    if is_direct:
        return wrapper
    try:
        children = graph.menu.children(wrapper)
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None
    if isinstance(child_idx, int) and 0 <= child_idx < len(children):
        ch = children[child_idx]
        if ch.get('kind') == 'container':
            return ch if ch.get('own_visible') is True else None
    for child in children[:_MAX_WRAPPER_CHILDREN]:
        if child.get('kind') == 'container' and child.get('own_visible') is True:
            return child
    return None


def _collect_wrapper_candidates(
    graph: DiscoveryPacket,
    wrappers: list[dict],
    *,
    skip_indices: set[int] | None = None,
    only_visible: bool = False,
) -> list[tuple[int, dict, dict, bool, int | None]]:
    """Collect ``(w_idx, wrapper, node, is_direct, child_idx)`` candidates from HUD wrappers."""
    candidates: list[tuple[int, dict, dict, bool, int | None]] = []
    for w_idx, wrapper in enumerate(wrappers):
        if skip_indices and w_idx in skip_indices:
            continue
        if wrapper.get('kind') != 'container':
            continue
        if only_visible and wrapper.get('own_visible') is not True:
            continue
        candidates.append((w_idx, wrapper, wrapper, True, None))
        try:
            kids = graph.menu.children(wrapper)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            kids = ()
        for c_idx, kid in enumerate(kids[:_MAX_WRAPPER_CHILDREN]):
            if kid.get('kind') == 'container':
                candidates.append((w_idx, wrapper, kid, False, c_idx))
    return candidates


def _find_active_humanoid_wheel(
    graph: DiscoveryPacket,
    root: dict | None,
    cache: UISessionCache | None,
) -> tuple[str, dict, dict] | None:
    """Find an open AccessWheel or ItemWheel under HumanoidHUDApp (fail-closed)."""
    if root is None or root.get('own_visible') is False:
        return None
    container = _read_reference_fast(graph, root, 'container', cache)
    if container is None or container.get('own_visible') is False:
        return None
    container_node = _display_node_for_ref(graph, container)
    if container_node is None or container_node.get('own_visible') is False:
        return None
    try:
        wrappers = list(graph.menu.children(container_node))
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None
    if not wrappers:
        return None

    bounded_wrappers = wrappers[:_MAX_HUD_WRAPPERS]
    wrapper_addrs = tuple(w.get('address') for w in bounded_wrappers)
    container_addr = container_node.get('address')
    root_disp = root.get('display')
    if cache is not None and isinstance(root_disp, int):
        cached = cache.humanoid_wheel_parts.get(root_disp)
        if (
            isinstance(cached, dict)
            and cached.get('container_addr') == container_addr
            and cached.get('wrapper_addrs') == wrapper_addrs
        ):
            parts = cached.get('parts')
            if isinstance(parts, dict) and parts:
                all_match = all(
                    isinstance(spec, tuple)
                    and len(spec) == 4
                    and 0 <= spec[0] < len(bounded_wrappers)
                    and bounded_wrappers[spec[0]].get('address') == spec[1]
                    for spec in parts.values()
                )
                if all_match:
                    invalidated = False
                    for kind in ('access_wheel', 'item_wheel'):
                        spec = parts.get(kind)
                        if spec is None:
                            continue
                        w_idx, _w_addr, is_direct, child_idx = spec
                        wheel_node = _resolve_wheel_node(graph, bounded_wrappers[w_idx], is_direct, child_idx)
                        if wheel_node is None:
                            continue
                        wheel_obj = _safe_from_display(graph, wheel_node)
                        if wheel_obj is None:
                            continue
                        if _safe_short_class_name(graph, wheel_obj, cache) == _WHEEL_KIND_TO_CLASS[kind]:
                            return (kind, wheel_obj, wheel_node)
                        # Visible cached slot now holds a different class; invalidate and re-discover.
                        cache.humanoid_wheel_parts.pop(root_disp, None)
                        invalidated = True
                        break
                    if not invalidated:
                        if len(parts) >= len(_WHEEL_KIND_TO_CLASS):
                            return None
                        # Partial cache: scan only uncached visible wrappers for any missing wheel.
                        cached_indices = {spec[0] for spec in parts.values()}
                        inc_candidates = _collect_wrapper_candidates(
                            graph,
                            bounded_wrappers,
                            skip_indices=cached_indices,
                            only_visible=True,
                        )
                        if inc_candidates:
                            inc_nodes = [entry[2] for entry in inc_candidates]
                            try:
                                inc_objs = _batch_from_display(graph, inc_nodes)
                            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                                raise
                            except Exception:
                                inc_objs = [_safe_from_display(graph, n) for n in inc_nodes]
                            merged_parts = dict(parts)
                            inc_visible_hits: dict[str, tuple[dict, dict]] = {}
                            for (w_idx, wrapper, node, is_direct, child_idx), obj in zip(inc_candidates, inc_objs):
                                if obj is None:
                                    continue
                                short_cls = _safe_short_class_name(graph, obj, cache)
                                kind = _WHEEL_CLASS_TO_KIND.get(short_cls)
                                if kind is None or kind in merged_parts:
                                    continue
                                w_addr = wrapper.get('address')
                                if isinstance(w_addr, int):
                                    merged_parts[kind] = (w_idx, w_addr, is_direct, child_idx)
                                if wrapper.get('own_visible') is True and node.get('own_visible') is True:
                                    inc_visible_hits[kind] = (obj, node)
                            if len(merged_parts) > len(parts):
                                cache.humanoid_wheel_parts[root_disp] = {
                                    'container_addr': container_addr,
                                    'wrapper_addrs': wrapper_addrs,
                                    'parts': merged_parts,
                                }
                            for kind in ('access_wheel', 'item_wheel'):
                                if kind in inc_visible_hits:
                                    obj, node = inc_visible_hits[kind]
                                    return (kind, obj, node)
                        return None
                else:
                    cache.humanoid_wheel_parts.pop(root_disp, None)
            else:
                cache.humanoid_wheel_parts.pop(root_disp, None)

    candidates = _collect_wrapper_candidates(graph, bounded_wrappers)
    if not candidates:
        return None
    cand_nodes = [entry[2] for entry in candidates]
    try:
        cand_objs = _batch_from_display(graph, cand_nodes)
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        cand_objs = [_safe_from_display(graph, n) for n in cand_nodes]

    discovered_parts: dict[str, tuple[int, int, bool, int | None]] = {}
    visible_hits: dict[str, tuple[dict, dict]] = {}
    for (w_idx, wrapper, node, is_direct, child_idx), obj in zip(candidates, cand_objs):
        if obj is None:
            continue
        short_cls = _safe_short_class_name(graph, obj, cache)
        kind = _WHEEL_CLASS_TO_KIND.get(short_cls)
        if kind is None or kind in discovered_parts:
            continue
        w_addr = wrapper.get('address')
        if isinstance(w_addr, int):
            discovered_parts[kind] = (w_idx, w_addr, is_direct, child_idx)
        if wrapper.get('own_visible') is True and node.get('own_visible') is True:
            visible_hits[kind] = (obj, node)

    if cache is not None and isinstance(root_disp, int) and discovered_parts:
        cache.humanoid_wheel_parts[root_disp] = {
            'container_addr': container_addr,
            'wrapper_addrs': wrapper_addrs,
            'parts': discovered_parts,
        }

    for kind in ('access_wheel', 'item_wheel'):
        if kind in visible_hits:
            obj, node = visible_hits[kind]
            return (kind, obj, node)
    return None


def _base_wheel_hit(
    *,
    screen_label: str,
    control_name: str,
    control_class: str,
    texts: tuple[str, ...],
    section_name: str | None = None,
    section_label: str | None = None,
    description: str | None = None,
    focused_index: int | None = None,
    list_count: int | None = None,
    enabled: bool | None = True,
) -> dict[str, Any]:
    return {
        'screen_label': screen_label,
        'section_name': section_name,
        'section_label': section_label,
        'popup_label': None,
        'control_name': control_name,
        'control_class': control_class,
        'texts': texts,
        'description': description,
        'focused_index': focused_index,
        'list_count': list_count,
        'enabled': enabled,
        'toggled': None,
        'expanded': None,
        'is_text_input': False,
        'input_value': None,
    }


def _extract_access_wheel_hit(
    graph: DiscoveryPacket,
    wheel_obj: dict,
    wheel_node: dict,
    cache: UISessionCache | None,
) -> dict[str, Any]:
    """Extract focus state from components::AccessWheel (Insight Hub, Hold Q)."""
    _ = wheel_node
    refs = _batch_refs(
        graph,
        wheel_obj,
        (
            'selectionTitle',
            'selectionDisabledText',
            '_centralFocus',
            '_topButton',
            '_bottomButton',
            '_leftCarouselMenu',
            '_rightCarouselMenu',
            'centralAnimation',
            'focusIndicator',
        ),
        cache,
        single_fn=_read_reference_fast,
    )
    selection_title = _read_text_from_ref_or_field(graph, refs.get('selectionTitle'), 'text', cache)
    disabled_text = _read_text_from_ref_or_field(graph, refs.get('selectionDisabledText'), 'text', cache)
    panel_name = _clean_text_token(_read_string_field_fast(graph, wheel_obj, '_panelName', cache))

    region: str | None = None
    region_checks = (
        ('top', '_topButton', False),
        ('bottom', '_bottomButton', False),
        ('left', '_leftCarouselMenu', True),
        ('right', '_rightCarouselMenu', True),
        ('center', '_centralFocus', False),
    )
    for rname, fld, is_carousel in region_checks:
        child_ref = refs.get(fld)
        if child_ref is None:
            continue
        if is_carousel:
            cvals = _batch_fields(
                graph, child_ref,
                (('_isFocused', 'boolean'), ('_selected', 'boolean')),
                cache, single_fn=_read_field_fast,
            )
            if cvals.get('_isFocused') is True or cvals.get('_selected') is True:
                region = rname
                break
        elif _read_field_fast(graph, child_ref, '_isFocused', 'boolean', cache) is True:
            region = rname
            break

    if region is None:
        ca = refs.get('centralAnimation')
        fi = refs.get('focusIndicator')
        if (ca is not None and ca.get('own_visible') is True
                and (fi is None or fi.get('own_visible') is False)):
            region = 'center'
        elif selection_title or disabled_text:
            region = 'selection'
        else:
            region = 'center'

    if region == 'center':
        return _base_wheel_hit(
            screen_label='Insight Hub',
            control_name='access_wheel_center',
            control_class='components::CentralFocusElement',
            texts=(_pick('중앙', 'Center'),),
            enabled=True,
        )

    if region in ('top', 'bottom'):
        btn_ref = refs.get('_topButton' if region == 'top' else '_bottomButton')
        selectable = (
            _read_field_fast(graph, btn_ref, '_selectable', 'boolean', cache)
            if btn_ref is not None else None
        )
        btn_label = (
            _clean_text_token(_read_string_field_fast(graph, btn_ref, '_label', cache))
            if btn_ref is not None else None
        )
        if not btn_label and btn_ref is not None:
            btn_label = _read_text_from_ref_or_field(graph, btn_ref, 'labelField', cache)
        default_title = 'Comms' if region == 'top' else 'Backpack'
        if selection_title:
            texts = (selection_title,)
            desc = disabled_text if (disabled_text and disabled_text != selection_title) else None
            enabled = False if (selectable is False or bool(disabled_text)) else True
        elif disabled_text:
            if btn_label and btn_label != disabled_text:
                texts = (btn_label,)
                desc = disabled_text
            else:
                texts = (disabled_text,)
                desc = None
            enabled = False
        else:
            texts = (btn_label or default_title,)
            desc = None
            enabled = False if selectable is False else True
        return _base_wheel_hit(
            screen_label='Insight Hub',
            control_name=f'access_wheel_{region}',
            control_class='components::AccessWheelButton',
            texts=texts,
            description=desc,
            enabled=enabled,
        )

    if region in ('left', 'right'):
        car_ref = refs.get('_leftCarouselMenu' if region == 'left' else '_rightCarouselMenu')
        f_idx = (
            _read_field_fast(graph, car_ref, '_focusedIndex', 'int32', cache)
            if car_ref is not None else None
        )
        ctl_name = (
            f'access_wheel_{region}_{f_idx}'
            if type(f_idx) is int and f_idx >= 0
            else f'access_wheel_{region}'
        )
        sec_label = _pick('왼쪽 메뉴', 'Left menu') if region == 'left' else _pick('오른쪽 메뉴', 'Right menu')
        if selection_title:
            texts = (selection_title,)
            desc = disabled_text if (disabled_text and disabled_text != selection_title) else None
            enabled = not bool(disabled_text)
        elif disabled_text:
            if panel_name and panel_name != disabled_text:
                texts = (panel_name,)
                desc = disabled_text
            else:
                texts = (disabled_text,)
                desc = None
            enabled = False
        elif panel_name:
            texts = (panel_name,)
            desc = None
            enabled = True
        else:
            texts = (sec_label,)
            desc = None
            enabled = True
        # Carousel indices count downward from length - 1 in AS3, so omit focused_index.
        return _base_wheel_hit(
            screen_label='Insight Hub',
            section_name=f'access_wheel_{region}',
            section_label=sec_label,
            control_name=ctl_name,
            control_class='components::CarouselMenu',
            texts=texts,
            description=desc,
            focused_index=None,
            enabled=enabled,
        )

    texts = (selection_title,) if selection_title else (disabled_text,)
    desc = (
        disabled_text
        if (selection_title and disabled_text and disabled_text != selection_title)
        else None
    )
    enabled = False if (disabled_text and not selection_title) else (not bool(disabled_text))
    return _base_wheel_hit(
        screen_label='Insight Hub',
        control_name='access_wheel_selection',
        control_class='components::AccessWheel',
        texts=texts,
        description=desc,
        enabled=enabled,
    )


def _extract_item_wheel_hit(
    graph: DiscoveryPacket,
    wheel_obj: dict,
    wheel_node: dict,
    cache: UISessionCache | None,
) -> dict[str, Any]:
    """Extract focus state from components::ItemWheel (Item Wheel I / Emote Wheel B)."""
    _ = wheel_node
    refs = _batch_refs(
        graph, wheel_obj, ('selectedItemDetails', 'blueAnim', 'orangeAnim', 'pointer'),
        cache, single_fn=_read_reference_fast,
    )
    sel_idx = _read_field_fast(graph, wheel_obj, '_currentSelectedItemIndex', 'int32', cache)
    orange_ref = refs.get('orangeAnim')
    blue_ref = refs.get('blueAnim')
    orange_vis = orange_ref is not None and orange_ref.get('own_visible') is True
    blue_vis = blue_ref is not None and blue_ref.get('own_visible') is True
    wheel_label = 'Emote Wheel' if (orange_vis and not blue_vis) else 'Item Wheel'

    if type(sel_idx) is not int or not (0 <= sel_idx < _ITEM_WHEEL_SLOT_COUNT):
        if sel_idx is None:
            slot_names = tuple(f'itemSlot{i}' for i in range(_ITEM_WHEEL_SLOT_COUNT))
            slot_refs = _batch_refs(graph, wheel_obj, slot_names, cache, single_fn=_read_reference_fast)
            for idx in range(_ITEM_WHEEL_SLOT_COUNT):
                s_ref = slot_refs.get(f'itemSlot{idx}')
                if s_ref is not None and _read_field_fast(graph, s_ref, '_isItemSelected', 'boolean', cache) is True:
                    sel_idx = idx
                    break

    details = refs.get('selectedItemDetails')
    if type(sel_idx) is not int or not (0 <= sel_idx < _ITEM_WHEEL_SLOT_COUNT):
        raw_name = tooltip = None
        if details is not None and details.get('own_visible') is not False:
            drefs = _batch_refs(
                graph, details, ('itemNameTF', 'tooltipLabel'),
                cache, single_fn=_read_reference_fast,
            )
            raw_name = _read_text_from_ref_or_field(graph, drefs.get('itemNameTF'), None, cache)
            tooltip = _read_text_from_ref_or_field(graph, drefs.get('tooltipLabel'), None, cache)
        center_txt = (
            raw_name
            if (raw_name and raw_name.casefold() != wheel_label.casefold())
            else _pick('중앙', 'Center')
        )
        return _base_wheel_hit(
            screen_label=wheel_label,
            control_name='item_wheel_center',
            control_class='components::ItemWheel',
            texts=(center_txt,),
            description=(tooltip if (tooltip and tooltip != center_txt) else None),
            enabled=True,
        )

    slot_ref = _read_reference_fast(graph, wheel_obj, f'itemSlot{sel_idx}', cache)
    slot_selectable = slot_label = slot_count = None
    if slot_ref is not None:
        slot_selectable = _read_field_fast(graph, slot_ref, '_isItemSelectable', 'boolean', cache)
        srefs = _batch_refs(
            graph, slot_ref, ('itemSlotLabel', 'itemCount'),
            cache, single_fn=_read_reference_fast,
        )
        slot_label = _read_text_from_ref_or_field(graph, srefs.get('itemSlotLabel'), 'labelField', cache)
        slot_count = _read_text_from_ref_or_field(graph, srefs.get('itemCount'), 'itemCountTF', cache)

    item_name = qty_str = action_label = tooltip = None
    detail_lines: list[str] = []
    if details is not None and details.get('own_visible') is not False:
        drefs = _batch_refs(
            graph, details,
            (
                'itemNameTF',
                'itemQuantityTF',
                'itemQuantityMaxTF',
                'itemActionLabel',
                'tooltipLabel',
                'itemDetailLine0',
                'itemDetailLine1',
            ),
            cache, single_fn=_read_reference_fast,
        )
        item_name = _read_text_from_ref_or_field(graph, drefs.get('itemNameTF'), None, cache)
        qty = _read_text_from_ref_or_field(graph, drefs.get('itemQuantityTF'), None, cache)
        qty_max = _read_text_from_ref_or_field(graph, drefs.get('itemQuantityMaxTF'), None, cache)
        action_label = _read_text_from_ref_or_field(graph, drefs.get('itemActionLabel'), None, cache)
        tooltip = _read_text_from_ref_or_field(graph, drefs.get('tooltipLabel'), None, cache)
        if qty and qty_max:
            qty_str = f'{qty}{qty_max}' if qty_max.startswith('/') else f'{qty}/{qty_max}'
        elif qty:
            qty_str = qty
        elif slot_count and item_name:
            qty_str = slot_count
        for line_key in ('itemDetailLine0', 'itemDetailLine1'):
            line_ref = drefs.get(line_key)
            if line_ref is None or line_ref.get('own_visible') is False:
                continue
            lrefs = _batch_refs(
                graph, line_ref, ('descriptionTF', 'valueTF'),
                cache, single_fn=_read_reference_fast,
            )
            d_txt = _read_text_from_ref_or_field(graph, lrefs.get('descriptionTF'), None, cache)
            v_txt = _read_text_from_ref_or_field(graph, lrefs.get('valueTF'), None, cache)
            if d_txt and v_txt:
                detail_lines.append(f'{d_txt}: {v_txt}')
            elif d_txt or v_txt:
                detail_lines.append(d_txt or v_txt or '')

    if item_name:
        parts = [item_name]
        if qty_str and qty_str not in item_name:
            parts.append(qty_str)
        if action_label and action_label.casefold() != item_name.casefold():
            parts.append(action_label)
        seen_low = {p.casefold() for p in parts}
        if slot_label and slot_label.casefold() not in seen_low:
            parts.append(slot_label)
            seen_low.add(slot_label.casefold())
        desc_items: list[str] = []
        desc_seen: set[str] = set()
        for line in detail_lines:
            lk = line.casefold()
            if line and lk not in desc_seen:
                desc_seen.add(lk)
                desc_items.append(line)
        if tooltip:
            tk = tooltip.casefold()
            if tk not in seen_low and tk not in desc_seen:
                desc_items.append(tooltip)
        description = ', '.join(desc_items) if desc_items else None
        enabled: bool | None = False if slot_selectable is False else True
    else:
        parts = [slot_label] if slot_label else [_pick('빈 슬롯', 'Empty slot')]
        description = None
        enabled = False if (slot_label and slot_selectable is False) else None

    return _base_wheel_hit(
        screen_label=wheel_label,
        control_name=f'item_wheel_slot_{sel_idx}',
        control_class='components::ItemWheelSlot',
        texts=tuple(parts),
        description=description,
        focused_index=sel_idx,
        list_count=_ITEM_WHEEL_SLOT_COUNT,
        enabled=enabled,
    )


def extract_humanoid_wheel_focus(
    graph: DiscoveryPacket,
    root: dict | None,
    cache: UISessionCache | None = None,
) -> dict[str, Any] | None:
    """Return a focus hit dict for an open AccessWheel/ItemWheel, or None when closed."""
    found = _find_active_humanoid_wheel(graph, root, cache)
    if found is None:
        return None
    kind, wheel_obj, wheel_node = found
    if kind == 'access_wheel':
        return _extract_access_wheel_hit(graph, wheel_obj, wheel_node, cache)
    if kind == 'item_wheel':
        return _extract_item_wheel_hit(graph, wheel_obj, wheel_node, cache)
    return None
