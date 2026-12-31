"""MapUIApp context, route summary, GalaxyMapLabelsApp overlay, and selection fallback readers."""
from __future__ import annotations

import math
import re
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.packet_session import number
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform._i18n import _pick, _t
from native.hubs.scaleform.dom import (
    _collect_named_texts,
    _collect_structured_texts,
    _find_ancestor,
    _merge_desc,
    _read_ref_or_child_node,
    _read_ref_or_child_text,
    _safe_from_display,
)
from native.hubs.scaleform.focus_format import _clean_text_token, _order_and_clean_texts
from native.hubs.scaleform.hud._fast_root import (
    _batch_fields,
    _batch_refs,
    capture_hud_fast_entry,
    validate_hud_roots_fast,
)
from native.hubs.scaleform.labels import POPUP_LABELS, SECTION_LABELS, _short_class_name
from native.hubs.scaleform.memory import (
    _cached_class_name,
    _display_node_with_name,
    _read_field_fast,
    _read_reference_fast,
    _read_string_field_fast,
    _safe_short_class_name,
)
from native.hubs.scaleform.models import UIReadAborted, UISessionCache
from native.hubs.scaleform.resources import (
    _read_registered_resources_fast,
    _read_resource_chain_fast,
    _sort_resources_for_class,
    _validate_group_non_target_holders,
)
from native.hubs.scaleform.screens.map_panels import (
    _MAP_LHS_PANEL_CLASSES,
    _MAP_POPUP_CLASSES,
    _find_visible_viewstack_child,
    _read_lhs_header_texts,
)
from native.hubs.scaleform.scheduler_discovery import read_ui_scheduler_components


def _peek_map_ui_context(
    graph: DiscoveryPacket,
    node: dict,
    obj: dict | None,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    section_label: str | None,
    popup_label: str | None,
    texts: tuple[str, ...],
    description: str | None,
    cache: UISessionCache | None,
) -> tuple[str | None, str | None, tuple[str, ...], str | None]:
    """Enrich MapUIApp controls with open drawer section labels, route slider/button labels, search hints, and popups."""
    node_name = node.get('name') or ''
    merged = list(texts)
    desc_parts: list[str] = []

    def _add_desc(val: str | None) -> None:
        if val and val not in merged and val not in desc_parts:
            desc_parts.append(val)

    # 1. MapUIApp popups (BookmarkAddPopup, BookmarkManagementPopup, ColonisationManagementPopup,
    #    ConstructionPopup, OperationsLoadingScreenPopup, InvitePopup).
    pop_anc = _find_ancestor(
        ancestors,
        classes=tuple(_MAP_POPUP_CLASSES),
        names=(
            'addPopup',
            'bookmarkMangementPopup',
            'bookmarkManagementPopup',
            'colonisationManagementPopup',
            'constructionPopup',
            'operationsLoadingScreenPopup',
            'invitePopup',
        ),
    )
    if pop_anc is not None:
        p_node, p_cls = pop_anc
        p_short = _short_class_name(p_cls)
        p_name = p_node.get('name') or ''
        p_obj = _safe_from_display(graph, p_node)
        if not popup_label:
            popup_label = POPUP_LABELS.get(p_short) or POPUP_LABELS.get(p_name)

        if p_short == 'BookmarkAddPopup' or p_name == 'addPopup':
            loc_obj, loc_node = _read_ref_or_child_node(graph, p_obj, p_node, 'locationDetails', cache, max_depth=2)
            if loc_obj is not None or loc_node is not None:
                for lfld in ('title', 'detail1', 'detail2', 'detail3'):
                    _add_desc(_read_ref_or_child_text(graph, loc_obj, loc_node, lfld, cache, max_depth=2))
            if not merged:
                if node_name == 'saveButton':
                    merged.append(_pick('저장', 'Save'))
                elif node_name == 'cancelButton':
                    merged.append(_pick('취소', 'Cancel'))
                elif node_name == 'favToggle':
                    merged.append(_pick('즐겨찾기', 'Favourite'))
                elif node_name == 'shareToggle':
                    merged.append(_pick('비행대대와 공유', 'Share with squadron'))
        elif p_short == 'BookmarkManagementPopup' or p_name in ('bookmarkMangementPopup', 'bookmarkManagementPopup'):
            bm_lbl = _read_ref_or_child_text(graph, p_obj, p_node, 'bookmarksLabel', cache, max_depth=2)
            cur_bm = _read_ref_or_child_text(graph, p_obj, p_node, 'currentBookmarks', cache, max_depth=2)
            max_bm = _read_ref_or_child_text(graph, p_obj, p_node, 'maxBookmarks', cache, max_depth=2)
            if bm_lbl and cur_bm and max_bm:
                _add_desc(f'{bm_lbl} {cur_bm}/{max_bm}')
            elif cur_bm and max_bm:
                _add_desc(f'{cur_bm}/{max_bm}')
            if not merged:
                for bfld in ('tabToolTip', 'bookmarkTitle', 'bookmarkTooltip'):
                    bt = _read_ref_or_child_text(graph, p_obj, p_node, bfld, cache, max_depth=3)
                    if bt:
                        merged.append(bt)
                        break
            else:
                _add_desc(_read_ref_or_child_text(graph, p_obj, p_node, 'bookmarkTooltip', cache, max_depth=2))
            side_anc = _find_ancestor(ancestors, classes=('BookmarkDetailsSidePanel',), names=('sidePanel',))
            if side_anc is not None:
                s_node, _ = side_anc
                s_obj = _safe_from_display(graph, s_node)
                for sfld in ('nameLabel', 'secondaryLabel', 'tertiaryLabel', 'infoLabel', 'actionLabel', 'warningLabel'):
                    _add_desc(_read_ref_or_child_text(graph, s_obj, s_node, sfld, cache, max_depth=2))
            empty_obj, empty_node = _read_ref_or_child_node(graph, p_obj, p_node, 'emptyCanvas', cache, max_depth=2)
            if empty_node is not None and empty_node.get('own_visible') is not False:
                for efld in ('emptyTitle', 'emptyTip'):
                    _add_desc(_read_ref_or_child_text(graph, p_obj, p_node, efld, cache, max_depth=2))
        elif p_short == 'ColonisationManagementPopup' or p_name == 'colonisationManagementPopup':
            if not merged:
                for cfld in ('tabToolTip', 'coloniesTitle', 'coloniesTooltip'):
                    ct = _read_ref_or_child_text(graph, p_obj, p_node, cfld, cache, max_depth=3)
                    if ct:
                        merged.append(ct)
                        break
            for cfld in ('yourColoniesLabel', 'coloniesTitle', 'coloniesTooltip', 'emptyTitle', 'emptyTip'):
                _add_desc(_read_ref_or_child_text(graph, p_obj, p_node, cfld, cache, max_depth=2))
        elif p_short == 'ConstructionPopup' or p_name == 'constructionPopup':
            for cfld in (
                'titleLabel', 'subTitleLabel', 'constructionTitleLabel', 'constructionSubLabel',
                'descriptioLabel', 'warningLabel', 'demolitionTimeLabel', 'timerLabel',
            ):
                _add_desc(_read_ref_or_child_text(graph, p_obj, p_node, cfld, cache, max_depth=3))
        elif p_short == 'OperationsLoadingScreenPopup' or p_name == 'operationsLoadingScreenPopup':
            _add_desc(_read_ref_or_child_text(graph, p_obj, p_node, 'loadingLabel', cache, max_depth=2))
        elif p_short == 'InvitePopup' or p_name == 'invitePopup':
            for ifld in ('title', 'pageLabel', 'noCommandersLabel'):
                _add_desc(_read_ref_or_child_text(graph, p_obj, p_node, ifld, cache, max_depth=2))

        return section_label, popup_label, tuple(merged), _merge_desc(description, desc_parts[:6])

    # 2. Search results vs search field inside GMNameSearchComponent.
    if short_cls == 'SearchResultButton' or node_name == 'bonusResultButton':
        section_label = _pick('검색 결과', 'Search Results')
    elif node_name == 'searchResultsList':
        section_label = _pick('검색 결과', 'Search Results')
        if not merged:
            merged.append(_pick('검색 결과 없음', 'No search results'))
    elif node_name == 'searchField':
        gns_anc = _find_ancestor(ancestors, classes=('GMNameSearchComponent',), names=('gmNameSearchComponent',))
        if gns_anc is not None:
            gns_obj = _safe_from_display(graph, gns_anc[0])
            if gns_obj is not None and _read_field_fast(graph, gns_obj, '_hasResults', 'boolean', cache) is True:
                _add_desc(_pick('검색 결과 있음, 아래 키로 선택', 'Results available, press Down to select'))

    # 3. Distinguish open LHS/RHS detail drawers from the outer icon toolbar via panel header.
    if short_cls not in ('LHSMenuButton', 'RHSMenuButton', 'SearchResultButton') and node_name != 'bonusResultButton':
        for anc_node, anc_cls in reversed(ancestors):
            anc_short = _short_class_name(anc_cls)
            if anc_short in _MAP_LHS_PANEL_CLASSES or anc_short.endswith('ComponentRHS'):
                anc_obj = _safe_from_display(graph, anc_node)
                hdr = _read_lhs_header_texts(graph, anc_obj, anc_node, cache, prefer_main=False)
                if hdr:
                    if anc_short == 'BookmarkListPanelComponent' and len(hdr) >= 2:
                        section_label = f'{hdr[0]}, {hdr[1]}'
                    else:
                        section_label = hdr[0]
                break

    # 4. GMRouteSettingsComponent: label Cargo Mass / FSD Boost NavSliders and local/destination buttons.
    rs_anc = _find_ancestor(ancestors, classes=('GMRouteSettingsComponent',))
    if rs_anc is not None:
        rs_node, _ = rs_anc
        rs_obj = _safe_from_display(graph, rs_node)
        if node_name == 'cargoMassSlider' or node_name == 'jumpRouteFSDBoostSlider':
            slider_lbl = (
                _pick('화물 중량', 'Cargo Mass')
                if node_name == 'cargoMassSlider'
                else _pick('FSD 부스트', 'FSD Boost')
            )
            # Collapse redundant numeric echo like ('0.0 unit(s)', '0.0 (0%)') -> ('화물 중량', '0.0 unit(s) (0%)')
            cleaned_vals: list[str] = []
            if len(merged) == 2 and 'unit' in merged[0].lower() and '(' in merged[1] and '%' in merged[1]:
                pct_m = re.search(r'\((\d+%)\)', merged[1])
                cleaned_vals.append(f'{merged[0]} ({pct_m.group(1)})' if pct_m else merged[0])
            else:
                cleaned_vals.extend(merged)
            if not cleaned_vals or cleaned_vals[0].casefold() != slider_lbl.casefold():
                merged = [slider_lbl] + cleaned_vals
            else:
                merged = cleaned_vals
            jr_obj, jr_node = _read_ref_or_child_node(graph, rs_obj, rs_node, 'jumpRangeLabels', cache, max_depth=2)
            if jr_node is not None and jr_node.get('own_visible') is not False:
                jr_texts, _ = _order_and_clean_texts(_collect_named_texts(graph, jr_node, max_nodes=16))
                if jr_texts:
                    _add_desc(' '.join(jr_texts[:4]))
        elif node_name == 'localButton':
            loc_lbl = (
                _read_ref_or_child_text(graph, rs_obj, rs_node, 'localLabel', cache, max_depth=2)
                or _pick('현재 성계 중심으로 이동', 'Centre on current system')
            )
            if loc_lbl and (not merged or merged[0].casefold() != loc_lbl.casefold()):
                merged.insert(0, loc_lbl)
        elif node_name == 'destinationButton':
            dest_lbl = (
                _read_ref_or_child_text(graph, rs_obj, rs_node, 'destinationLabel', cache, max_depth=2)
                or _pick('목적지 중심으로 이동', 'Centre on destination')
            )
            if dest_lbl and (not merged or merged[0].casefold() != dest_lbl.casefold()):
                merged.insert(0, dest_lbl)

    # 5. MinMaxSliderComponent (e.g. Population Range minSlider / maxSlider).
    if node_name in ('minSlider', 'maxSlider'):
        mm_lbl = _pick('최소', 'Minimum') if node_name == 'minSlider' else _pick('최대', 'Maximum')
        if not merged or merged[0].casefold() != mm_lbl.casefold():
            merged.insert(0, mm_lbl)

    return section_label, popup_label, tuple(merged), _merge_desc(description, desc_parts[:6])


_BOOKMARK_CONTAINER_CLASSES = frozenset({'BookmarkListPanelComponent', 'ViewStack'})
_BOOKMARK_SKIP_CHILD_NAMES = frozenset({
    'backgroundIconAsset', 'background', 'backgroundFrame', 'gradient',
    'hitBox', 'vScrollbar', 'hScrollbar', 'track', 'thumb', 'arrow',
    'emptyState', 'lhsHeader',
})


def _visible_row_children(graph: DiscoveryPacket, parent: dict) -> list[dict]:
    try:
        return [
            ch for ch in graph.menu.children(parent)
            if ch.get('kind') == 'container'
            and ch.get('own_visible') is not False
            and (ch.get('name') or '') not in _BOOKMARK_SKIP_CHILD_NAMES
        ][:32]
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return []


def _count_visible_bookmark_rows(
    graph: DiscoveryPacket, list_node: dict | None, cache: UISessionCache | None,
    *, max_nodes: int = 48, max_depth: int = 3,
) -> tuple[int, bool]:
    """Count visible BookmarkButton rows (or direct text-bearing row containers) in bookmarkList."""
    if list_node is None or list_node.get('own_visible') is False or list_node.get('kind') != 'container':
        return 0, False
    queue: list[tuple[dict, int]] = [(list_node, 0)]
    seen: set[int] = set()
    bm_count = 0
    truncated = False
    while queue and len(seen) < max_nodes:
        cur, depth = queue.pop(0)
        addr = cur['address']
        if addr in seen or cur.get('own_visible') is False:
            continue
        seen.add(addr)
        if addr != list_node['address'] and cur.get('kind') == 'container':
            cur_obj = _safe_from_display(graph, cur)
            cur_short = _safe_short_class_name(graph, cur_obj, cache)
            if cur_short == 'BookmarkButton':
                bm_count += 1
                continue
        if depth < max_depth and cur.get('kind') == 'container':
            try:
                children = graph.menu.children(cur)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                children = ()
            visible_children = [
                ch for ch in children
                if ch.get('own_visible') is not False and (ch.get('name') or '') not in _BOOKMARK_SKIP_CHILD_NAMES
            ]
            if len(visible_children) > 32:
                truncated = True
            for ch in visible_children[:32]:
                if ch['address'] not in seen:
                    queue.append((ch, depth + 1))
    if queue:
        truncated = True
    if bm_count > 0:
        return bm_count, truncated

    per_child = 4
    max_rows = max(1, max_nodes // per_child)
    top_children = _visible_row_children(graph, list_node)
    seen_wrappers: set[int] = {list_node['address']}
    for _ in range(3):
        if (
            len(top_children) == 1
            and (top_children[0].get('name') or '') in ('_content', 'content', '_itemRendererContainer')
        ):
            wrap_addr = top_children[0].get('address')
            if wrap_addr is None or wrap_addr in seen_wrappers:
                break
            seen_wrappers.add(wrap_addr)
            top_children = _visible_row_children(graph, top_children[0])
        else:
            break
    fb_count = sum(1 for ch in top_children[:max_rows] if _collect_named_texts(graph, ch, max_nodes=per_child))
    fb_truncated = len(top_children) > max_rows
    return fb_count, fb_truncated


def _peek_map_bookmark_panel_state(
    graph: DiscoveryPacket, node: dict, obj: dict | None, short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...], section_label: str | None,
    texts: tuple[str, ...], description: str | None, cache: UISessionCache | None,
    *, prefer_bookmark_summary: bool = False,
) -> tuple[str | None, tuple[str, ...], str | None, bool]:
    """Read BookmarkListPanelComponent state when focus sits on its container during hydration."""
    node_name = node.get('name') or ''
    if not (
        short_cls in _BOOKMARK_CONTAINER_CLASSES
        or node_name in ('panelsViewStack', 'bookmarkList')
        or (short_cls == 'VMenu' and node_name == '')
    ):
        return section_label, texts, description, False

    bm_obj: dict | None = None
    bm_node: dict | None = None
    list_node: dict | None = node if node_name == 'bookmarkList' else None
    if short_cls == 'BookmarkListPanelComponent':
        bm_obj, bm_node = obj, node
    else:
        bm_anc = _find_ancestor(ancestors, classes=('BookmarkListPanelComponent',))
        if bm_anc is not None:
            bm_node = bm_anc[0]
            bm_obj = _safe_from_display(graph, bm_node)

    if bm_node is None and list_node is None:
        if node_name == 'panelsViewStack' or short_cls == 'ViewStack':
            vs_obj, vs_node = obj, node
        else:
            vs_anc = _find_ancestor(ancestors, names=('panelsViewStack',), classes=('ViewStack',))
            vs_node = vs_anc[0] if vs_anc is not None else None
            vs_obj = _safe_from_display(graph, vs_node) if vs_node is not None else None
        if vs_node is not None:
            c_obj, c_node = _find_visible_viewstack_child(graph, vs_obj, vs_node, cache)
            if c_node is not None:
                c_short = _safe_short_class_name(graph, c_obj, cache)
                if c_short == 'BookmarkListPanelComponent':
                    bm_obj, bm_node = c_obj, c_node
                elif c_short not in _MAP_LHS_PANEL_CLASSES:
                    cand_obj, cand_node = _read_ref_or_child_node(
                        graph, c_obj, c_node, 'bookmarkList', cache, max_depth=2,
                    )
                    if cand_obj is not None or cand_node is not None:
                        bm_obj, bm_node, list_node = c_obj, c_node, cand_node

    if bm_node is None and list_node is None:
        return section_label, texts, description, False
    if (bm_obj is not None or bm_node is not None) and (not section_label or section_label == 'Left panel'):
        hdr = _read_lhs_header_texts(graph, bm_obj, bm_node, cache, prefer_main=False)
        if hdr:
            section_label = f'{hdr[0]}, {hdr[1]}' if len(hdr) >= 2 else hdr[0]

    can_replace = (not texts) or prefer_bookmark_summary
    if bm_obj is not None or bm_node is not None:
        empty_obj, empty_node = _read_ref_or_child_node(graph, bm_obj, bm_node, 'emptyState', cache, max_depth=2)
        empty_hidden = (
            (empty_node is not None and empty_node.get('own_visible') is False)
            or (empty_obj is not None and (
                empty_obj.get('own_visible') is False
                or any(
                    _read_field_fast(graph, empty_obj, vf, 'boolean', cache) is False
                    for vf in ('includeInLayoutAndVisible', 'visible')
                )
            ))
        )
        if (empty_obj is not None or empty_node is not None) and not empty_hidden:
            empty_parts: list[str] = []
            for efld in ('emptyTitle', 'emptyDescription'):
                val = _read_ref_or_child_text(graph, empty_obj, empty_node, efld, cache, max_depth=2)
                if val and val not in empty_parts:
                    empty_parts.append(val)
            if not empty_parts and empty_node is not None:
                raw_empty, _ = _order_and_clean_texts(_collect_named_texts(graph, empty_node, max_nodes=16))
                empty_parts.extend(p for p in raw_empty if p not in empty_parts)
            if empty_parts:
                out_texts = tuple(empty_parts) if can_replace else texts
                out_desc = description
                if can_replace and out_desc:
                    norm_desc = ' '.join(out_desc.split()).casefold()
                    if norm_desc and any(norm_desc in ' '.join(t.split()).casefold() for t in out_texts):
                        out_desc = None
                return section_label, out_texts, out_desc, False

    if list_node is None and (bm_obj is not None or bm_node is not None):
        _, list_node = _read_ref_or_child_node(graph, bm_obj, bm_node, 'bookmarkList', cache, max_depth=2)
    count, truncated = _count_visible_bookmark_rows(graph, list_node, cache, max_nodes=48, max_depth=3)
    if count > 0:
        if not can_replace:
            return section_label, texts, description, False
        if truncated:
            return (
                section_label,
                (_pick(f'북마크 {count}개 이상, 아래 키로 선택', f'{count}+ bookmarks, press Down to select'),),
                description,
                False,
            )
        en_cue = '1 bookmark, press Down to select' if count == 1 else f'{count} bookmarks, press Down to select'
        return section_label, (_pick(f'북마크 {count}개, 아래 키로 선택', en_cue),), description, False
    if can_replace:
        return section_label, (), description, True
    return section_label, texts, description, False


def _read_map_route_summary(
    graph: DiscoveryPacket,
    content_obj: dict,
    cache: UISessionCache | None,
    *,
    include_no_route: bool = True,
    include_location: bool = True,
) -> tuple[str, ...]:
    """Read concise current-system / plotted-route summary from MapUIApp.overlayRouteTracker."""
    rt_ref = _read_reference_fast(graph, content_obj, 'overlayRouteTracker', cache)
    if rt_ref is None or rt_ref.get('own_visible') is False or rt_ref.get('display') not in graph.nodes:
        return ()
    rt_node = _display_node_with_name(graph, rt_ref['display'], path=[])
    named = _collect_named_texts(graph, rt_node, max_nodes=48)
    if not named:
        return ()
    by_name: dict[str, str] = {}
    ordered_extra: list[str] = []
    for fname, raw in named:
        tok = _clean_text_token(raw)
        if not tok:
            continue
        key = (fname or '').strip()
        if key and key not in by_name:
            by_name[key] = tok
        elif tok not in ordered_extra:
            ordered_extra.append(tok)

    out: list[str] = []
    loc = by_name.get('locationLbl')
    if loc and include_location:
        out.append(_t('현재 성계 {}', 'Current system {}', loc))
    no_route = by_name.get('noRouteSet')
    dest = by_name.get('destination') or by_name.get('destinationLbl')
    jumps = by_name.get('destinationJumps') or by_name.get('jumpsLbl')
    nxt = by_name.get('nextJump') or by_name.get('nextJumpLbl')
    warn = by_name.get('warningLine')
    if dest:
        out.append(_t('경로 목적지 {}', 'Route destination {}', dest))
    if jumps:
        out.append(jumps)
    if nxt and nxt != dest:
        out.append(_t('다음 점프 {}', 'Next jump {}', nxt))
    if warn:
        out.append(warn)
    if not dest and no_route and include_no_route:
        out.append(no_route)
    if not out and not (loc and not include_location):
        stexts, _ = _collect_structured_texts(graph, rt_node, max_nodes=48)
        for txt in stexts:
            low = txt.lower()
            if not include_no_route and low in ('no route set', 'current system'):
                continue
            if not include_location and low.startswith('current system'):
                continue
            if txt not in out:
                out.append(txt)
    return tuple(out[:4])


def _read_galaxy_map_item_details(
    graph: DiscoveryPacket,
    item_ui_obj: dict,
    field_name: str,
    cache: UISessionCache | None,
    *,
    det_ref: dict | None = None,
) -> dict[str, Any] | None:
    """Read one components::ItemDetails slot (focusedItemDetails/selectedItemDetails)."""
    det = det_ref if det_ref is not None else _read_reference_fast(graph, item_ui_obj, field_name, cache)
    if det is None:
        return None
    dvals = _batch_fields(
        graph,
        det,
        (('_desiredVisiblity', 'boolean'), ('_progressAmount', 'number')),
        cache,
        single_fn=_read_field_fast,
    )
    vis_desired = dvals.get('_desiredVisiblity')
    if vis_desired is False or (vis_desired is None and det.get('own_visible') is False):
        return None
    lbl = _clean_text_token(_read_string_field_fast(graph, det, '_label', cache))
    tip = _clean_text_token(_read_string_field_fast(graph, det, '_tooltipLabel', cache))
    prog = dvals.get('_progressAmount')
    if (not lbl or not tip) and det.get('display') in graph.nodes:
        dnode = _display_node_with_name(graph, det['display'], path=[])
        if not lbl:
            lbl = _read_ref_or_child_text(graph, det, dnode, 'labelFieldContainer', cache, max_depth=3)
        if not tip:
            tip = _read_ref_or_child_text(graph, det, dnode, 'tooltipContainer', cache, max_depth=3)
    if not lbl:
        return None
    holding_active = isinstance(prog, (int, float)) and math.isfinite(prog) and 0.12 <= prog < 0.99
    return {
        'label': lbl,
        'tooltip': tip if (tip and tip != lbl) else None,
        'holding_active': holding_active,
    }


_GALAXY_MAP_LABELS_CLASSES = frozenset({'GalaxyMapLabelsApp'})


def _read_galaxy_map_labels_from_root(
    graph: DiscoveryPacket,
    root: dict,
    cache: UISessionCache | None,
) -> dict[str, Any] | None:
    is_open = _read_field_fast(graph, root, '_isOpen', 'boolean', cache)
    if is_open is False:
        return None
    item_ui = _read_reference_fast(graph, root, '_itemUI', cache)
    if item_ui is None or item_ui.get('own_visible') is False:
        return None
    det_refs = _batch_refs(
        graph, item_ui, ('focusedItemDetails', 'selectedItemDetails'), cache, single_fn=_read_reference_fast,
    )
    f_ref = det_refs.get('focusedItemDetails')
    s_ref = det_refs.get('selectedItemDetails')
    focused = _read_galaxy_map_item_details(graph, item_ui, 'focusedItemDetails', cache, det_ref=f_ref) if f_ref is not None else None
    selected = _read_galaxy_map_item_details(graph, item_ui, 'selectedItemDetails', cache, det_ref=s_ref) if s_ref is not None else None
    if focused is None and selected is None:
        return None
    return {'focused': focused, 'selected': selected, 'current': None}


def _read_galaxy_map_labels_overlay(
    io,
    module_base: int,
    cache: UISessionCache | None,
) -> dict[str, Any] | None:
    """Read focused/selected 3D star/body cards from GalaxyMapLabelsApp._itemUI in the current packet."""
    fast_hit = validate_hud_roots_fast(
        io, module_base, cache, 'galaxy_map_labels',
        read_chain_fn=_read_resource_chain_fast,
        class_name_fn=_cached_class_name,
        packet_cls=DiscoveryPacket,
    )
    if fast_hit is not None and fast_hit['targets']:
        tgt = fast_hit['targets'][0]
        return _read_galaxy_map_labels_from_root(tgt['graph'], tgt['root'], cache)

    try:
        _bid = getattr(getattr(io, 'session', None), 'build_id', None)
        registry = read_ui_scheduler_components(
            io.read, io.module_read, build_id=_bid, module_base=module_base,
            recheck=False,
        )
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None
    comps = registry.get('components') or ()
    if not comps:
        return None

    order = list(range(len(comps)))
    if (cache is not None and cache.galaxy_map_labels_component_index is not None
            and 0 <= cache.galaxy_map_labels_component_index < len(comps)):
        idx0 = cache.galaxy_map_labels_component_index
        order = [idx0] + [i for i in order if i != idx0]

    seen: set[int] = set()
    all_settled = True
    scan_clean = True
    try:
        io._button_group_meta = {}
    except Exception:
        pass
    for comp_idx in order:
        comp = comps[comp_idx]
        try:
            group = _read_registered_resources_fast(io, module_base, comp)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            all_settled = False
            continue
        if not group.get('settled'):
            all_settled = False
            continue
        mgr = number(group['manager'])
        verified_holders = _validate_group_non_target_holders(
            io, cache, group['resources'], _GALAXY_MAP_LABELS_CLASSES, seen,
        )
        rows = _sort_resources_for_class(group['resources'], cache, 'GalaxyMapLabelsApp')
        for row in rows:
            res = number(row['resource'])
            if res in seen:
                continue
            seen.add(res)
            if cache is not None and verified_holders and res in verified_holders:
                pre_cls = cache.get_resource_class(res)
                if pre_cls is not None and pre_cls != 'GalaxyMapLabelsApp':
                    continue
            graph = DiscoveryPacket(io, module_base)
            try:
                chain = _read_resource_chain_fast(io, module_base, res, number(row['node']) + 16, mgr)
                root_addr = number(chain['root'])
                holder_addr = number(chain['holder']) if 'holder' in chain else None
                if cache is not None:
                    prev_root = cache.resource_roots.get(res)
                    prev_holder = cache.resource_holders.get(res)
                    if ((prev_root is not None and prev_root != root_addr)
                            or (prev_holder is not None and holder_addr is not None and prev_holder != holder_addr)):
                        cache.invalidate_resource(res, clear_traits=True)
                    cached_cls = cache.get_resource_class(res, root_addr, holder_addr=holder_addr)
                    if cached_cls is not None and cached_cls != 'GalaxyMapLabelsApp':
                        continue
                root = graph.from_display(root_addr, number(chain['root_owner_slot']))
                cls = _cached_class_name(graph, root, cache)
                if cache is not None:
                    cache.set_resource_class(res, cls, root_addr, holder_addr=holder_addr)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                scan_clean = False
                continue
            if cls != 'GalaxyMapLabelsApp':
                continue
            if cache is not None:
                cache.galaxy_map_labels_component_index = comp_idx
                if all_settled and scan_clean:
                    entry = capture_hud_fast_entry(
                        io, module_base, registry,
                        [{
                            'comp_idx': comp_idx,
                            'res': res,
                            'node_addr': number(row['node']),
                            'mgr': mgr,
                            'expected_root': root_addr,
                            'expected_holder': holder_addr,
                            'expected_cls': cls,
                        }],
                        all_settled=all_settled,
                    )
                    if entry is not None:
                        cache.hud_roots_fast['galaxy_map_labels'] = entry
            return _read_galaxy_map_labels_from_root(graph, root, cache)
    return None


def _read_map_selection_fallback(
    graph: DiscoveryPacket,
    content_node: dict,
    cache: UISessionCache | None,
    *,
    is_system_map: bool,
    labels_overlay: dict[str, Any] | None = None,
) -> tuple[str | None, str | None, tuple[str, ...], str | None] | None:
    """Read 3D cursor/selected star/system/body summary when MapUIApp is in canvas mode (no button focused)."""
    try:
        content_obj = graph.from_display(content_node['address'], content_node['owner_slot'])
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None

    focused_lbl = labels_overlay.get('focused') if isinstance(labels_overlay, dict) else None
    selected_lbl = labels_overlay.get('selected') if isinstance(labels_overlay, dict) else None

    # 0. Active 3D/2D map cursor card from GalaxyMapLabelsApp._itemUI.focusedItemDetails.
    if isinstance(focused_lbl, dict) and focused_lbl.get('label'):
        parts: list[str] = [focused_lbl['label']]
        if focused_lbl.get('holding_active'):
            parts.append(_pick('길게 누르는 중', 'Holding'))
        if focused_lbl.get('tooltip'):
            parts.append(focused_lbl['tooltip'])
        try:
            for rp in _read_map_route_summary(
                graph, content_obj, cache, include_no_route=False, include_location=False,
            ):
                if rp not in parts:
                    parts.append(rp)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            pass
        return 'map_cursor', _pick('지도 커서', 'Map cursor'), tuple(parts[:6]), None

    # 1. If a star/system/body is selected, rightHandPanel._currentDisplayedPanel holds its summary.
    try:
        rhp = _read_reference_fast(graph, content_obj, 'rightHandPanel', cache)
        if rhp is not None and rhp.get('own_visible') is not False:
            cur_p = _read_reference_fast(graph, rhp, '_currentDisplayedPanel', cache)
            if cur_p is not None and cur_p.get('own_visible') is not False and cur_p.get('display') in graph.nodes:
                cnode = _display_node_with_name(graph, cur_p['display'], path=[])
                stexts, sdesc = _collect_structured_texts(graph, cnode, max_nodes=180)
                if stexts:
                    merged = list(stexts[:8])
                    if isinstance(selected_lbl, dict) and selected_lbl.get('label'):
                        sel_name = selected_lbl['label']
                        if not any(sel_name.casefold() in m.casefold() for m in merged):
                            merged.insert(0, sel_name)
                    route_parts = _read_map_route_summary(
                        graph, content_obj, cache, include_no_route=False, include_location=False,
                    )
                    for rp in route_parts:
                        if rp not in merged:
                            merged.append(rp)
                    return 'rightHandPanel', SECTION_LABELS['rightHandPanel'], tuple(merged), sdesc
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        pass

    # 1b. Selected star/body card from GalaxyMapLabelsApp even when rightHandPanel drawer is collapsed.
    if isinstance(selected_lbl, dict) and selected_lbl.get('label'):
        parts = [selected_lbl['label']]
        if selected_lbl.get('holding_active'):
            parts.append(_pick('길게 누르는 중', 'Holding'))
        if selected_lbl.get('tooltip'):
            parts.append(selected_lbl['tooltip'])
        try:
            for rp in _read_map_route_summary(
                graph, content_obj, cache, include_no_route=False, include_location=False,
            ):
                if rp not in parts:
                    parts.append(rp)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            pass
        return 'map_selected', _pick('선택된 위치', 'Selected'), tuple(parts[:6]), None

    # 2. Otherwise announce overlay header + current system / active route.
    summary: list[str] = []
    ov_field = 'systemMapOverlay' if is_system_map else 'galaxyMapOverlay'
    try:
        ov_ref = _read_reference_fast(graph, content_obj, ov_field, cache)
        if ov_ref is not None and ov_ref.get('own_visible') is not False and ov_ref.get('display') in graph.nodes:
            ov_node = _display_node_with_name(graph, ov_ref['display'], path=[])
            for fname, raw in _collect_named_texts(graph, ov_node, max_nodes=32):
                if fname in ('timeField', 'dateField'):
                    continue
                tok = _clean_text_token(raw)
                if tok and tok.lower() not in ('region :', 'region:', 'galaxy map') and tok not in summary:
                    summary.append(tok)
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        pass

    try:
        for rp in _read_map_route_summary(graph, content_obj, cache, include_no_route=True):
            if rp not in summary:
                summary.append(rp)
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        pass

    if not summary:
        return None
    return ov_field, None, tuple(summary[:6]), None
