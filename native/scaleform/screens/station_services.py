"""Starport services, StationContact, TradeCargo, ShipShop, and StationMenu context readers."""
from __future__ import annotations

from elite_access.native_client import NativeReadError
from native.menu_discovery import DiscoveryPacket
from native.menu_watch_probe import PacketAnchorChanged
from native.scaleform.companion import read_confirmation_stepper_button_parts
from native.scaleform.dom import (
    _collect_named_texts,
    _collect_structured_texts,
    _find_ancestor,
    _label_from_slot_metadata,
    _merge_desc,
    _read_ref_or_child_all_texts,
    _read_ref_or_child_node,
    _read_ref_or_child_text,
    _read_tooltip_item_texts,
    _safe_from_display,
)
from native.scaleform.focus_format import _clean_text_token, _order_and_clean_texts
from native.scaleform.labels import _STEPPER_CLASSES, _short_class_name
from native.scaleform.memory import (
    _display_node_with_name,
    _read_number_field,
    _read_reference_fast,
    _read_references_fast,
    _resolve_slot_offset,
)
from native.scaleform.models import UIReadAborted, UISessionCache
from native.scaleform.screens._batch import (
    _read_refs_or_child_nodes_batch,
    _read_refs_or_child_texts_batch,
)
from native.scaleform.screens.shipyard import _peek_ship_shop_context
from native.scaleform.screens.widgets import (
    _read_label_container_text,
    _read_numeric_stepper_texts,
)


_STATION_CONTACT_POPUP_CLASSES: tuple[str, ...] = (
    'StationContactPopup',
    'AbstractBasicPanel',
    'BasicPanel',
    'AuthorityLayout',
    'JurisdictionPanel',
    'SurrenderSubPanel',
    'AbstractSurrenderSubPanel',
    'SearchAndRescuePanel',
    'ContactButton',
)
_REPAIR_BTN_TO_SCHEMATIC: dict[str, str] = {
    'cockpitRepair': 'cockpit',
    'integrityRepair': 'integrity',
    'hullRepair': 'hull',
    'paintworkRepair': 'paintwork',
    'hatchRepair': 'cargoHatch',
}


def _peek_ship_services_status(
    graph: DiscoveryPacket,
    ancestors: tuple[tuple[dict, str | None], ...],
    cache: UISessionCache | None = None,
) -> tuple[str | None, str | None]:
    """Resolve hovered Ship Services icon label and status notice from StatusPanel / shipStatusContainer."""
    status_node: dict | None = None
    for anc_node, anc_cls in reversed(ancestors):
        if anc_node.get('name') == 'statusPanel' or _short_class_name(anc_cls) == 'StatusPanel':
            status_node = anc_node
            break
    if status_node is not None:
        try:
            sp_obj = graph.from_display(status_node['address'], status_node['owner_slot'])
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            sp_obj = None
        if sp_obj is not None:
            # On live StatusPanel, _currentMaintenanceChildFocused is non-null iff a bottom
            # Ship Services DSStationButton is hovered/focused; when the slot exists on a cataloged
            # traits object and is null, buttonNameLabel still holds the default section header.
            has_maint_slot = (
                hasattr(graph, 'ensure_catalog')
                and _resolve_slot_offset(graph, sp_obj, '_currentMaintenanceChildFocused', 'reference_wrapper', cache) is not None
            )
            sp_refs = _read_references_fast(
                graph, sp_obj,
                ('_currentMaintenanceChildFocused', 'buttonNameLabel', 'notificationContainer', 'notificationLabel'),
                cache,
            ) if has_maint_slot else _read_references_fast(
                graph, sp_obj,
                ('buttonNameLabel', 'notificationContainer', 'notificationLabel'),
                cache,
            )
            maint_child = sp_refs.get('_currentMaintenanceChildFocused') if has_maint_slot else None
            if has_maint_slot and maint_child is None:
                return None, None

            def _lbl_from_ref(ref: dict | None) -> str | None:
                if ref is None or ref.get('own_visible') is False:
                    return None
                daddr = ref.get('display')
                if daddr is None or daddr not in graph.nodes:
                    return None
                dnode = _display_node_with_name(graph, daddr, path=[])
                if dnode.get('own_visible') is False:
                    return None
                for _fn, raw in _collect_named_texts(graph, dnode, max_nodes=12):
                    norm = ' '.join(raw.replace('\r\n', '\n').replace('\r', '\n').split())
                    if norm and not norm.startswith('$'):
                        return norm
                return None

            heading = _lbl_from_ref(sp_refs.get('buttonNameLabel')) if sp_refs.get('buttonNameLabel') is not None else _read_label_container_text(graph, sp_obj, 'buttonNameLabel', cache)
            notif_cont = sp_refs.get('notificationContainer')
            if notif_cont is not None and notif_cont.get('own_visible') is False:
                notice = None
            elif sp_refs.get('notificationLabel') is not None:
                notice = _lbl_from_ref(sp_refs.get('notificationLabel'))
            else:
                notice = _read_label_container_text(graph, sp_obj, 'notificationLabel', cache)
            if heading:
                if notice and notice.lower() == heading.lower():
                    notice = None
                return heading, notice

    target_node: dict | None = None
    for anc_node, _anc_cls in reversed(ancestors):
        if anc_node.get('name') == 'shipStatusContainer':
            target_node = anc_node
            break
    if target_node is None and status_node is not None:
        # FocusScope._mostRecentlyFocusedChild can jump from StatusPanel straight to DSStationButton,
        # skipping intermediate VBox containers; locate shipStatusContainer beneath StatusPanel.
        queue = [status_node]
        seen: set[int] = set()
        while queue and len(seen) < 96:
            cur = queue.pop(0)
            addr = cur['address']
            if addr in seen or cur.get('own_visible') is False:
                continue
            seen.add(addr)
            if cur.get('name') == 'shipStatusContainer':
                target_node = cur
                break
            if cur.get('kind') == 'container':
                try:
                    for ch in graph.menu.children(cur)[:24]:
                        if ch['address'] not in seen:
                            queue.append(ch)
                except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                    raise
                except Exception:
                    pass
    if target_node is None:
        return None, None

    # Prefer named buttonNameLabel / notificationLabel containers inside shipStatusContainer.
    named_heading: str | None = None
    named_notice: str | None = None
    q_lbl = [target_node]
    seen_lbl: set[int] = set()
    while q_lbl and len(seen_lbl) < 64 and (named_heading is None or named_notice is None):
        cur = q_lbl.pop(0)
        caddr = cur['address']
        if caddr in seen_lbl or cur.get('own_visible') is False:
            continue
        seen_lbl.add(caddr)
        cname = cur.get('name') or ''
        if cname == 'notificationContainer' and cur.get('own_visible') is False:
            continue
        if cname == 'buttonNameLabel' and named_heading is None:
            for _fn, raw in _collect_named_texts(graph, cur, max_nodes=8):
                tok = _clean_text_token(raw)
                if tok:
                    named_heading = tok
                    break
            continue
        if cname == 'notificationLabel' and named_notice is None:
            for _fn, raw in _collect_named_texts(graph, cur, max_nodes=8):
                tok = _clean_text_token(raw)
                if tok:
                    named_notice = tok
                    break
            continue
        if cur.get('kind') == 'container':
            try:
                for ch in graph.menu.children(cur)[:24]:
                    if ch['address'] not in seen_lbl:
                        q_lbl.append(ch)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                pass
    if named_heading:
        if named_notice and named_notice.lower() == named_heading.lower():
            named_notice = None
        return named_heading, named_notice

    named_texts = _collect_named_texts(graph, target_node, max_nodes=120)
    unnamed: list[str] = []
    for fname, raw in named_texts:
        if fname:
            continue
        norm = ' '.join(raw.replace('\r\n', '\n').replace('\r', '\n').split())
        if norm and not norm.startswith('$'):
            if not unnamed or unnamed[-1].lower() != norm.lower():
                unnamed.append(norm)
    if not unnamed:
        return None, None
    if len(unnamed) == 1:
        return unnamed[0], None
    return unnamed[-2], unnamed[-1]


def _peek_ship_services_heading(
    graph: DiscoveryPacket,
    ancestors: tuple[tuple[dict, str | None], ...],
    cache: UISessionCache | None = None,
) -> str | None:
    """Resolve hovered Ship Services icon label from enclosing shipStatusContainer or StatusPanel."""
    heading, _notice = _peek_ship_services_status(graph, ancestors, cache)
    return heading


def _peek_station_contact_context(
    graph: DiscoveryPacket,
    node: dict,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    section_label: str | None,
    texts: tuple[str, ...],
    description: str | None,
    cache: UISessionCache | None,
) -> tuple[str | None, tuple[str, ...], str | None]:
    """Extract StationContactApp headers, tabToolTip, ShipRepair, Refuel, Restock, Cartographics, Authority, SAR."""
    # 1. AbstractBasicPanel.header (titleField / subtitleField) as live game section header
    bp = _find_ancestor(ancestors, classes=('AbstractBasicPanel', 'BasicPanel'))
    if bp is not None:
        bp_node, _ = bp
        bp_obj = _safe_from_display(graph, bp_node)
        hdr_obj, hdr_node = _read_ref_or_child_node(graph, bp_obj, bp_node, 'header', cache, max_depth=2)
        if hdr_obj is not None or hdr_node is not None:
            hdr_txts = _read_refs_or_child_texts_batch(
                graph, hdr_obj, hdr_node, ('titleField', 'subtitleField'), cache, max_depth=2,
            )
            htitle = hdr_txts['titleField']
            hsub = hdr_txts['subtitleField']
            if htitle:
                section_label = f'{htitle}, {hsub}' if (hsub and hsub.lower() != htitle.lower()) else htitle

    # 2. CategoryTabButton / TogglableDisabledCategoryTab -> sibling tabToolTip or _icon/_iconFrame fallback
    if short_cls in ('CategoryTabButton', 'TogglableDisabledCategoryTab') and not texts:
        tab_anc = _find_ancestor(
            ancestors,
            classes=('AbstractTabbedPanelsLayout', 'AdvancedMaintenanceLayout', 'AuthorityLayout',
                     'CartographicsSystemLayout', 'FacilitiesPanel'),
        )
        if tab_anc is None and ancestors:
            tab_anc = ancestors[-1]
        if tab_anc is not None:
            t_node, _ = tab_anc
            t_obj = _safe_from_display(graph, t_node)
            tip_obj, tip_node = _read_ref_or_child_node(graph, t_obj, t_node, 'tabToolTip', cache, max_depth=3)
            tip_texts = _read_tooltip_item_texts(graph, tip_obj, tip_node, cache)
            if tip_texts:
                texts = tip_texts
        if not texts:
            btn_obj = _safe_from_display(graph, node)
            if btn_obj is not None:
                icon_lbl = _label_from_slot_metadata(graph, btn_obj, cache)
                if icon_lbl:
                    texts = (icon_lbl,)

    # 3. ShipRepairPanel ProgressBarDSButton -> repairLabel + costLabel + schematic ShipRepairItem percentages
    srp = _find_ancestor(ancestors, classes=('ShipRepairPanel',))
    if srp is not None and (short_cls == 'ProgressBarDSButton' or (node.get('name') or '') in (*_REPAIR_BTN_TO_SCHEMATIC, 'repairAllBtn')):
        srp_node, _ = srp
        srp_obj = _safe_from_display(graph, srp_node)
        srp_txts = _read_refs_or_child_texts_batch(
            graph, srp_obj, srp_node, ('repairLabel', 'costLabel'), cache,
        )
        rlbl = srp_txts['repairLabel']
        clbl = srp_txts['costLabel']
        merged = list(texts)
        if rlbl and rlbl not in merged:
            merged.insert(0, rlbl)
        sch_obj, sch_node = _read_ref_or_child_node(graph, srp_obj, srp_node, 'schematic', cache, max_depth=2)
        btn_name = node.get('name') or ''
        if sch_obj is not None or sch_node is not None:
            item_key = _REPAIR_BTN_TO_SCHEMATIC.get(btn_name)
            if item_key:
                si_obj, si_node = _read_ref_or_child_node(graph, sch_obj, sch_node, item_key, cache, max_depth=2)
                pct_txt = _read_ref_or_child_text(graph, si_obj, si_node, 'valueLabel', cache, max_depth=2)
                if not pct_txt and si_obj is not None:
                    pct_num = _read_number_field(graph, si_obj, '_percentage', cache)
                    if pct_num is not None:
                        pct_txt = f'{round(pct_num * 100) if 0.0 <= pct_num <= 1.0 else round(pct_num)}%'
                if pct_txt and pct_txt not in merged:
                    merged.append(pct_txt)
            elif btn_name == 'repairAllBtn' or not item_key:
                sch_parts: list[str] = []
                sch_nodes = _read_refs_or_child_nodes_batch(
                    graph, sch_obj, sch_node, ('cockpit', 'integrity', 'hull', 'paintwork', 'cargoHatch'),
                    cache, max_depth=2,
                )
                for sfield in ('cockpit', 'integrity', 'hull', 'paintwork', 'cargoHatch'):
                    si_obj, si_node = sch_nodes[sfield]
                    if si_obj is None and si_node is None:
                        continue
                    si_txts = _read_refs_or_child_texts_batch(
                        graph, si_obj, si_node, ('labelField', 'valueLabel'), cache, max_depth=2,
                    )
                    snm = si_txts['labelField']
                    sval = si_txts['valueLabel']
                    if snm and sval:
                        sch_parts.append(f'{snm}: {sval}')
                if sch_parts:
                    description = _merge_desc(description, sch_parts)
        if clbl and clbl not in merged:
            merged.append(clbl)
        return section_label, tuple(merged), description

    # 4. RefuelPanel -> progressBar + stats
    rfp = _find_ancestor(ancestors, classes=('RefuelPanel',))
    if rfp is not None:
        rfp_node, _ = rfp
        rfp_obj = _safe_from_display(graph, rfp_node)
        rf_parts: list[str] = []
        rf_nodes = _read_refs_or_child_nodes_batch(
            graph, rfp_obj, rfp_node, ('progressBar', 'stats'), cache, max_depth=2,
        )
        pb_obj, pb_node = rf_nodes['progressBar']
        if pb_node is not None:
            pb_texts, _ = _order_and_clean_texts(_collect_named_texts(graph, pb_node, max_nodes=32))
            rf_parts.extend(pb_texts)
        elif pb_obj is not None and isinstance(pb_obj.get('text'), str):
            tok = _clean_text_token(pb_obj['text'])
            if tok:
                rf_parts.append(tok)
        st_obj, st_node = rf_nodes['stats']
        if st_node is not None:
            st_texts, _ = _collect_structured_texts(graph, st_node, max_nodes=32)
            rf_parts.extend(st_texts[:6])
        elif st_obj is not None and isinstance(st_obj.get('text'), str):
            tok = _clean_text_token(st_obj['text'])
            if tok:
                rf_parts.append(tok)
        if rf_parts:
            description = _merge_desc(description, rf_parts)
        return section_label, texts, description

    # 5. ConfirmationStepperButton (RepairAndRestockComponentsPanel / VehicleRestockPanel / LimpetRestockPanel)
    csb = _find_ancestor(ancestors, classes=('ConfirmationStepperButton',))
    if csb is not None:
        cname = node.get('name') or ''
        merged = list(texts)
        if cname in ('confirmButton', 'cancelButton') or short_cls in _STEPPER_CLASSES:
            csb_node, _ = csb
            csb_obj = _safe_from_display(graph, csb_node)
            title_txt, step_txts = read_confirmation_stepper_button_parts(graph, csb_node, csb_obj, cache)
            if title_txt and title_txt not in merged:
                merged.insert(0, title_txt)
            for st in step_txts:
                if st not in merged:
                    merged.append(st)
        return section_label, tuple(merged), description

    # 5a. LimpetRestockPanel (cargo/jumpRange) + LimpetConfirmationButton / DescriptionConfirmationButton
    lcb = (
        (node, short_cls)
        if short_cls in ('LimpetConfirmationButton', 'DescriptionConfirmationButton')
        else _find_ancestor(ancestors, classes=('LimpetConfirmationButton', 'DescriptionConfirmationButton'))
    )
    if lcb is not None and not texts:
        lcb_node, _ = lcb
        lcb_obj = _safe_from_display(graph, lcb_node)
        lcb_txts = _read_refs_or_child_texts_batch(
            graph, lcb_obj, lcb_node, ('labelField', 'descriptionField'), cache, max_depth=2,
        )
        if lcb_txts['labelField']:
            texts = (lcb_txts['labelField'],)
        if lcb_txts['descriptionField']:
            description = _merge_desc(description, [lcb_txts['descriptionField']])
    lrp = _find_ancestor(ancestors, classes=('LimpetRestockPanel',))
    if lrp is not None:
        lrp_node, _ = lrp
        lrp_obj = _safe_from_display(graph, lrp_node)
        lrp_txts = _read_refs_or_child_texts_batch(
            graph, lrp_obj, lrp_node, ('cargo', 'jumpRange'), cache, max_depth=2,
        )
        lparts = [lrp_txts[k] for k in ('cargo', 'jumpRange') if lrp_txts[k] and lrp_txts[k] not in texts]
        if lparts:
            description = _merge_desc(description, lparts)

    # 5b. Empty states in RepairAndRestockComponentsPanel / VehicleRestockPanel
    rr = _find_ancestor(ancestors, classes=('RepairAndRestockComponentsPanel', 'VehicleRestockPanel'))
    if rr is not None and not texts:
        rr_node, _ = rr
        rr_obj = _safe_from_display(graph, rr_node)
        for efld in ('emptyItem', 'emptyHangarItem'):
            et, _ = _read_ref_or_child_all_texts(graph, rr_obj, rr_node, efld, cache, max_depth=2)
            if et:
                return section_label, et, description

    # 6. CartographicsSystemLayout / CartographicsAftermathLayout
    ca = _find_ancestor(ancestors, classes=('CartographicsAftermathLayout',))
    if ca is not None:
        ca_node, _ = ca
        ca_obj = _safe_from_display(graph, ca_node)
        ptexts, pdesc = _read_ref_or_child_all_texts(graph, ca_obj, ca_node, 'panel', cache, max_depth=2, max_nodes=120, structured=True)
        if not texts and ptexts:
            texts = ptexts[:10]
            if not description and pdesc:
                description = pdesc
        elif ptexts:
            description = _merge_desc(description, list(ptexts[:8]))
        return section_label, texts, description

    cs = _find_ancestor(ancestors, classes=('CartographicsSystemLayout',))
    if cs is not None:
        cs_node, _ = cs
        cs_obj = _safe_from_display(graph, cs_node)
        warn = _read_ref_or_child_text(graph, cs_obj, cs_node, 'warning', cache)
        if warn and warn not in texts:
            description = _merge_desc(description, [warn])
        return section_label, texts, description

    # 7. SurrenderSubPanel (critical detention warning context)
    sur = _find_ancestor(ancestors, classes=('SurrenderSubPanel', 'AbstractSurrenderSubPanel'))
    if sur is not None:
        sur_node, _ = sur
        sur_obj = _safe_from_display(graph, sur_node)
        sur_flds = ('headerLoc', 'factionName', 'bountyHeaderLoc', 'bountyLabel', 'surrenderInfoLoc')
        sur_txts = _read_refs_or_child_texts_batch(graph, sur_obj, sur_node, sur_flds, cache)
        sparts: list[str] = []
        for sfld in sur_flds:
            st = sur_txts[sfld]
            if st and st not in texts and st not in sparts:
                sparts.append(st)
        return section_label, texts, _merge_desc(description, sparts)

    # 8. JurisdictionPanel
    jp = _find_ancestor(ancestors, classes=('JurisdictionPanel',))
    if jp is not None:
        jp_node, _ = jp
        jp_obj = _safe_from_display(graph, jp_node)
        jp_flds = ('bonus', 'emptyHeader', 'emptyDescription')
        jp_txts = _read_refs_or_child_texts_batch(graph, jp_obj, jp_node, jp_flds, cache)
        jparts: list[str] = []
        for jfld in jp_flds:
            jt = jp_txts[jfld]
            if jt and jt not in texts and jt not in jparts:
                jparts.append(jt)
        if not texts and jparts:
            return section_label, tuple(jparts), description
        return section_label, texts, _merge_desc(description, jparts)

    # 9. SearchAndRescuePanel
    sar = _find_ancestor(ancestors, classes=('SearchAndRescuePanel',))
    if sar is not None:
        sar_node, _ = sar
        sar_obj = _safe_from_display(graph, sar_node)
        sar_txts = _read_refs_or_child_texts_batch(graph, sar_obj, sar_node, ('title', 'description'), cache)
        sar_parts: list[str] = []
        for sfld in ('title', 'description'):
            st = sar_txts[sfld]
            if st and st not in texts and st not in sar_parts:
                sar_parts.append(st)
        return section_label, texts, _merge_desc(description, sar_parts)

    return section_label, texts, description


def _peek_trade_cargo_context(
    graph: DiscoveryPacket,
    node: dict,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    texts: tuple[str, ...],
    description: str | None,
    cache: UISessionCache | None,
) -> tuple[tuple[str, ...], str | None]:
    """Extract TradeCargoMenu2App BuySellPopup details and sibling GeneralMarketInfo."""
    # 1. BuySellPopup
    bsp = _find_ancestor(ancestors, classes=('BuySellPopup',), names=('buySellPopup',))
    if bsp is not None:
        bsp_node, _ = bsp
        bsp_obj = _safe_from_display(graph, bsp_node)
        bsp_txts = _read_refs_or_child_texts_batch(
            graph, bsp_obj, bsp_node, ('itemLabel', 'cargoInfo'), cache,
        )
        item_lbl = bsp_txts['itemLabel']
        cargo_info = bsp_txts['cargoInfo']
        gbs_obj, gbs_node = _read_ref_or_child_node(graph, bsp_obj, bsp_node, 'generalBuySellData', cache, max_depth=3)
        gbs_txts = _read_refs_or_child_texts_batch(
            graph, gbs_obj, gbs_node, ('totalValue', 'perItemValue', 'missionNotification'), cache, max_depth=2,
        )
        total_v = gbs_txts['totalValue']
        per_v = gbs_txts['perItemValue']
        m_notif = gbs_txts['missionNotification']
        step_txts: tuple[str, ...] = ()
        if short_cls not in _STEPPER_CLASSES:
            st_obj, st_node = _read_ref_or_child_node(graph, gbs_obj, gbs_node, 'stockStepper', cache, max_depth=2)
            step_txts = _read_numeric_stepper_texts(graph, st_node, st_obj, cache) if st_node is not None else ()

        merged = list(texts)
        merged_compact = {''.join(t.split()).casefold() for t in merged}
        if item_lbl and ''.join(item_lbl.split()).casefold() not in merged_compact:
            merged.insert(0, item_lbl)
            merged_compact.add(''.join(item_lbl.split()).casefold())
        if short_cls not in _STEPPER_CLASSES:
            for st in step_txts:
                st_key = ''.join(st.split()).casefold()
                if st_key not in merged_compact:
                    merged.append(st)
                    merged_compact.add(st_key)
        if total_v and ''.join(total_v.split()).casefold() not in merged_compact:
            merged.append(total_v)
            merged_compact.add(''.join(total_v.split()).casefold())
        dparts: list[str] = []
        for dp in (per_v, cargo_info, m_notif):
            if dp and ''.join(dp.split()).casefold() not in merged_compact and dp not in dparts:
                dparts.append(dp)
        return tuple(merged), _merge_desc(description, dparts)

    # 1b. Right-hand scrollable commodity info pane (paneContents VBox):
    # keep concise mission/warning summary in texts and move the long nearby-systems trade table to description.
    if node.get('name') == 'paneContents' and len(texts) >= 4:
        _TABLE_HEADINGS = frozenset({
            'consumed by:', 'also produced by:', 'produced by:', 'exported to:', 'imported from:', 'description',
        })
        summary_lines: list[str] = []
        detail_lines: list[str] = []
        in_table = False
        for tok in texts:
            tl = tok.strip().lower()
            if tl in _TABLE_HEADINGS:
                in_table = True
                if tl != 'description':
                    detail_lines.append(tok)
                continue
            if not in_table:
                summary_lines.append(tok)
            else:
                if any(k in tl for k in ('mission', 'illicit', 'prohibited', 'stolen', 'illegal')):
                    if tok not in summary_lines:
                        summary_lines.append(tok)
                else:
                    detail_lines.append(tok)
        if not summary_lines:
            summary_lines = [t for t in texts if t.strip().lower() not in _TABLE_HEADINGS][:3]
            detail_lines = [t for t in texts if t not in summary_lines and t.strip().lower() != 'description']
        if len(summary_lines) > 4:
            overflow = [t for t in summary_lines[4:] if t not in detail_lines]
            detail_lines = overflow + detail_lines
            summary_lines = summary_lines[:4]
        return tuple(summary_lines), _merge_desc(description, detail_lines)

    # 2. Market list item -> sibling Content.marketInfo (GeneralMarketInfo)
    if _find_ancestor(ancestors, names=('marketContainer',)) is not None and not description:
        content = _find_ancestor(ancestors, classes=('Content',))
        if content is None and ancestors:
            content = ancestors[0]
        if content is not None:
            c_node, _ = content
            c_obj = _safe_from_display(graph, c_node)
            mi_obj, mi_node = _read_ref_or_child_node(graph, c_obj, c_node, 'marketInfo', cache, max_depth=2)
            if mi_obj is not None or mi_node is not None:
                gmi_obj, gmi_node = _read_ref_or_child_node(graph, mi_obj, mi_node, 'generalMarketInfo', cache, max_depth=3)
                target_o, target_n = (gmi_obj, gmi_node) if (gmi_obj is not None or gmi_node is not None) else (mi_obj, mi_node)
                mparts: list[str] = []
                mflds = (
                    'buySellLabel', 'profitItem', 'itemValue', 'incomeItem',
                    'demandInfo', 'warningInfo', 'rareInfo', 'missionNotification', 'description',
                )
                m_nodes = _read_refs_or_child_nodes_batch(
                    graph, target_o, target_n, mflds, cache, max_depth=2,
                )
                for mfld in mflds:
                    m_obj, m_node = m_nodes[mfld]
                    if m_node is not None:
                        mt, _ = _collect_structured_texts(graph, m_node, max_nodes=16)
                    elif m_obj is not None and isinstance(m_obj.get('text'), str):
                        tok = _clean_text_token(m_obj['text'])
                        mt = (tok,) if tok else ()
                    else:
                        mt = ()
                    for tok in mt[:3]:
                        if tok not in texts and tok not in mparts:
                            mparts.append(tok)
                if mparts:
                    return texts, _merge_desc(description, mparts[:6])
    return texts, description


def _peek_station_menu_context(
    graph: DiscoveryPacket,
    node: dict,
    ancestors: tuple[tuple[dict, str | None], ...],
    popup_label: str | None,
    texts: tuple[str, ...],
    description: str | None,
    cache: UISessionCache | None,
) -> tuple[str | None, tuple[str, ...], str | None]:
    """Extract StationMenu2App BoardSelection modal and NewsBoardLayout."""
    bs = _find_ancestor(ancestors, classes=('BoardSelection',), names=('boardSelection',))
    if bs is not None:
        bs_node, _ = bs
        bs_obj = _safe_from_display(graph, bs_node)
        plbl = _read_ref_or_child_text(graph, bs_obj, bs_node, 'portLabel', cache, max_depth=2)
        if plbl:
            popup_label = plbl
        return popup_label, texts, description

    nb = _find_ancestor(ancestors, classes=('NewsBoardLayout',))
    if nb is not None and not texts:
        ntexts, ndesc = _collect_structured_texts(graph, nb[0], max_nodes=120)
        if ntexts:
            return popup_label, ntexts[:8], _merge_desc(description, [ndesc] if ndesc else [])
    return popup_label, texts, description
