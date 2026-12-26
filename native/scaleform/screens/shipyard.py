"""Data-First ShipShop2App (Shipyard) model and explicit-ref panel extraction."""
from __future__ import annotations

import math
import re
from typing import Any

from elite_access.native_client import NativeReadError
from native.menu_discovery import DiscoveryPacket
from native.menu_watch_probe import PacketAnchorChanged
from native.scaleform._i18n import _pick, _t
from native.scaleform.as3_data import read_as3_dynamic_object
from native.scaleform.dom import (
    _collect_structured_texts,
    _find_ancestor,
    _merge_desc,
    _read_ref_or_child_node,
    _read_ref_or_child_text,
    _safe_from_display,
)
from native.scaleform.focus_format import _clean_text_token
from native.scaleform.models import UIReadAborted, UISessionCache
from native.scaleform.screens._batch import (
    _read_refs_or_child_nodes_batch,
    _read_refs_or_child_texts_batch,
)


_SHIP_CARD_CLASSES = frozenset({
    'HomeScreenStoredShipButton',
    'StoredShipMenuItem',
    'ShipMenuItem',
})
_SHIP_DATA_KEYS = (
    'category',
    'shipName',
    'shipModelName',
    'shipModel',
    'location',
    'marketName',
    'systemName',
    'system',
    'isBundleShip',
    'shipTransferData',
    'shipLegalData',
)
_CATEGORY_LABELS = {
    2: ('다른 스테이션 보관', 'Stored elsewhere'),
    3: ('번들 함선', 'Bundle ship'),
}
_LEGAL_STATUS_LABELS = {
    1: ('지역 수배', 'Wanted local'),
    2: ('타 성계 수배', 'Wanted remote'),
    3: ('벌금 부과', 'Fined'),
    4: ('압류됨', 'Impounded'),
}
_NATIVE_ETA_RE = re.compile(r'\b\d+\s*(?:h|hr|hrs|min|mins|sec|secs|s)\b', re.IGNORECASE)


def _append_unique(out: list[str], value: str | None) -> None:
    if not value:
        return
    tok = _clean_text_token(value)
    if not tok:
        return
    key = ''.join(tok.split()).casefold()
    if key and all(''.join(existing.split()).casefold() != key for existing in out):
        out.append(tok)


def _as_int_enum(val: Any) -> int | None:
    if type(val) is int:
        return val
    if isinstance(val, float) and math.isfinite(val) and val.is_integer():
        return int(val)
    return None


def _format_transfer_time_seconds(raw_secs: Any) -> str | None:
    if isinstance(raw_secs, bool) or not isinstance(raw_secs, (int, float)):
        return None
    fsecs = float(raw_secs)
    if not math.isfinite(fsecs):
        return None
    secs = int(round(fsecs))
    if secs <= 0:
        return None
    mins, rem_s = divmod(secs, 60)
    hrs, rem_m = divmod(mins, 60)
    if hrs > 0:
        return _t('{}시간 {}분', '{}h {}m', hrs, rem_m) if rem_m else _t('{}시간', '{}h', hrs)
    if mins > 0:
        return _t('{}분', '{}m', mins)
    return _t('{}초', '{}s', rem_s)


def _read_ship_card_from_data(
    graph: DiscoveryPacket,
    obj: dict | None,
    cache: UISessionCache | None,
    *,
    skip_formatted_eta: bool = False,
) -> tuple[list[str], list[str]]:
    """Read Shipyard card fields directly from AS3 `_data` (primary, detail)."""
    if obj is None:
        return [], []
    data = read_as3_dynamic_object(graph, obj, '_data', _SHIP_DATA_KEYS, cache, max_depth=2)
    if not data:
        return [], []

    primary: list[str] = []
    details: list[str] = []

    name = data.get('shipName')
    model = data.get('shipModelName') or data.get('shipModel')
    if isinstance(name, str):
        _append_unique(primary, name)
    if isinstance(model, str):
        _append_unique(primary, model)

    cat = _as_int_enum(data.get('category'))
    if cat is not None and cat in _CATEGORY_LABELS:
        _append_unique(details, _pick(*_CATEGORY_LABELS[cat]))
    elif data.get('isBundleShip') is True:
        _append_unique(details, _pick(*_CATEGORY_LABELS[3]))

    market = data.get('marketName') or data.get('location')
    system = data.get('systemName') or data.get('system')
    if isinstance(market, str):
        _append_unique(details, market)
    if isinstance(system, str):
        _append_unique(details, system)

    tx_data = data.get('shipTransferData')
    if isinstance(tx_data, dict):
        if tx_data.get('inTransit') is True or tx_data.get('isInTransit') is True:
            _append_unique(details, _pick('이송 중', 'In transit'))
        time_txt = tx_data.get('timeText') or tx_data.get('transferTimeText')
        if isinstance(time_txt, str):
            _append_unique(details, time_txt)
        elif not skip_formatted_eta:
            fmt_t = _format_transfer_time_seconds(tx_data.get('transferTime') or tx_data.get('time'))
            if fmt_t:
                _append_unique(details, fmt_t)
        cost_txt = tx_data.get('costText')
        if isinstance(cost_txt, str):
            _append_unique(details, cost_txt)
        else:
            cost_val = tx_data.get('transferCost') if tx_data.get('transferCost') is not None else tx_data.get('cost')
            if isinstance(cost_val, (int, float)) and not isinstance(cost_val, bool) and cost_val > 0:
                _append_unique(details, _t('이송 비용 {:,} Cr', 'Transfer cost {:,} Cr', int(round(cost_val))))

    legal_data = data.get('shipLegalData')
    if isinstance(legal_data, dict):
        lstat = _as_int_enum(legal_data.get('legalStatus'))
        if lstat is not None and lstat in _LEGAL_STATUS_LABELS:
            _append_unique(details, _pick(*_LEGAL_STATUS_LABELS[lstat]))
        for lkey, ko_fmt, en_fmt in (
            ('releaseCost', '압류 해제 비용 {:,} Cr', 'Release fee {:,} Cr'),
            ('fineAmount', '벌금 {:,} Cr', 'Fine {:,} Cr'),
            ('bountyAmount', '현상금 {:,} Cr', 'Bounty {:,} Cr'),
        ):
            lval = legal_data.get(lkey)
            if isinstance(lval, (int, float)) and not isinstance(lval, bool) and lval > 0:
                _append_unique(details, _t(ko_fmt, en_fmt, int(round(lval))))

    return primary, details


def _read_card_explicit_refs(
    graph: DiscoveryPacket,
    node: dict,
    obj: dict | None,
    short_cls: str,
    cache: UISessionCache | None,
) -> tuple[list[str], list[str]]:
    """Read explicit verified AS3 skin/item fields as fallback when `_data` is partial or absent."""
    primary: list[str] = []
    details: list[str] = []
    if short_cls == 'HomeScreenStoredShipButton':
        txts = _read_refs_or_child_texts_batch(
            graph, obj, node,
            (
                'shipName', 'shipModelName', 'currentShip', 'locationTitle',
                'bundleDeployLabel', 'systemLabel', 'locationLabel',
                'locationThisStation', 'transferTimeLabel',
            ),
            cache, max_depth=4,
        )
        for fld in ('shipName', 'shipModelName'):
            _append_unique(primary, txts.get(fld))
        for fld in (
            'currentShip', 'bundleDeployLabel', 'locationThisStation',
            'locationTitle', 'locationLabel', 'systemLabel', 'transferTimeLabel',
        ):
            _append_unique(details, txts.get(fld))
    elif short_cls == 'StoredShipMenuItem':
        txts = _read_refs_or_child_texts_batch(
            graph, obj, node,
            ('shipName', 'shipModel', 'transferTimeLabel', 'modifiedModuleCount', 'guardianModuleCount'),
            cache, max_depth=3,
        )
        for fld in ('shipName', 'shipModel'):
            _append_unique(primary, txts.get(fld))
        _append_unique(details, txts.get('transferTimeLabel'))
        mod_cnt = txts.get('modifiedModuleCount')
        if mod_cnt and mod_cnt.strip().lstrip('0') != '':
            _append_unique(details, _t('개조 모듈 {}', 'Modified modules {}', mod_cnt))
        grd_cnt = txts.get('guardianModuleCount')
        if grd_cnt and grd_cnt.strip().lstrip('0') != '':
            _append_unique(details, _t('가디언 모듈 {}', 'Guardian modules {}', grd_cnt))
    elif short_cls == 'ShipMenuItem':
        txts = _read_refs_or_child_texts_batch(
            graph, obj, node, ('shipModelName', 'shipCost'), cache, max_depth=3,
        )
        _append_unique(primary, txts.get('shipModelName'))
        _append_unique(details, txts.get('shipCost'))
    return primary, details


def _read_tx_details(
    graph: DiscoveryPacket,
    owner_obj: dict | None,
    owner_node: dict | None,
    cache: UISessionCache | None,
) -> list[str]:
    tx_obj, tx_node = _read_ref_or_child_node(graph, owner_obj, owner_node, 'transactionDetails', cache, max_depth=3)
    if tx_obj is None and tx_node is None:
        return []
    tparts: list[str] = []
    tx_nodes = _read_refs_or_child_nodes_batch(
        graph, tx_obj, tx_node,
        ('shipModelName', 'totalLine', 'balanceRemainingLine', 'transactionLines'),
        cache, max_depth=2,
    )
    for fld in ('shipModelName', 'totalLine', 'balanceRemainingLine'):
        vt_obj, vt_node = tx_nodes[fld]
        if vt_node is not None:
            vt, _ = _collect_structured_texts(graph, vt_node, max_nodes=32)
        elif vt_obj is not None and isinstance(vt_obj.get('text'), str):
            tok = _clean_text_token(vt_obj['text'])
            vt = (tok,) if tok else ()
        else:
            vt = ()
        for tok in vt:
            _append_unique(tparts, tok)
    tl_obj, tl_node = tx_nodes['transactionLines']
    if tl_node is not None:
        lines_t, _ = _collect_structured_texts(graph, tl_node, max_nodes=32)
    elif tl_obj is not None and isinstance(tl_obj.get('text'), str):
        tok = _clean_text_token(tl_obj['text'])
        lines_t = (tok,) if tok else ()
    else:
        lines_t = ()
    for tok in lines_t[:4]:
        _append_unique(tparts, tok)
    return tparts


def _read_panel_fields(
    graph: DiscoveryPacket,
    panel_pair: tuple[dict | None, dict | None],
    fields: tuple[str, ...],
    cache: UISessionCache | None,
) -> list[str]:
    p_obj, p_node = panel_pair
    if p_obj is None and p_node is None:
        return []
    out: list[str] = []
    if p_node is not None and p_node.get('kind') == 'text':
        if p_obj is not None and isinstance(p_obj.get('text'), str):
            _append_unique(out, p_obj['text'])
        if not out:
            try:
                raw_txt = graph.menu.text(p_node)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                raw_txt = None
            if isinstance(raw_txt, str):
                _append_unique(out, raw_txt)
        return out
    if p_node is not None and (p_obj is None or 'traits' not in p_obj):
        p_obj = _safe_from_display(graph, p_node) or p_obj
    txts = _read_refs_or_child_texts_batch(graph, p_obj, p_node, fields, cache, max_depth=2)
    for fld in fields:
        _append_unique(out, txts.get(fld))
    if not out and p_obj is not None and isinstance(p_obj.get('text'), str):
        _append_unique(out, p_obj['text'])
    return out


def _peek_ship_shop_context(
    graph: DiscoveryPacket,
    node: dict,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    texts: tuple[str, ...],
    description: str | None,
    cache: UISessionCache | None,
    *,
    obj: dict | None = None,
) -> tuple[tuple[str, ...], str | None]:
    """Extract ShipShop2App cards, HomeScreen, ShipBrowserScreen panels, and ConfirmationPopup."""
    merged: list[str] = []
    dparts: list[str] = []

    if short_cls in _SHIP_CARD_CLASSES:
        card_obj = obj if obj is not None else _safe_from_display(graph, node)
        ref_pri, ref_det = _read_card_explicit_refs(graph, node, card_obj, short_cls, cache)
        has_native_eta = any(
            _NATIVE_ETA_RE.search(t) for t in (list(texts) + ref_det) if isinstance(t, str)
        )
        data_pri, data_det = _read_ship_card_from_data(
            graph, card_obj, cache, skip_formatted_eta=has_native_eta,
        )
        for tok in data_pri + ref_pri + list(texts):
            _append_unique(merged, tok)
        for tok in data_det + ref_det:
            if all(''.join(m.split()).casefold() != ''.join(tok.split()).casefold() for m in merged):
                _append_unique(dparts, tok)
    else:
        for tok in texts:
            _append_unique(merged, tok)

    sbs = _find_ancestor(ancestors, classes=('ShipBrowserScreen',), names=('shipBrowserScreen',))
    sbs_obj = _safe_from_display(graph, sbs[0]) if sbs is not None else None
    sbs_node = sbs[0] if sbs is not None else None

    # 1. ConfirmationPopup + sibling TransactionDetails
    cp = _find_ancestor(ancestors, classes=('ConfirmationPopup',), names=('confirmationPopup',))
    if cp is not None:
        cp_node, _ = cp
        cp_obj = _safe_from_display(graph, cp_node)
        cparts: list[str] = []
        lbl = _read_ref_or_child_text(graph, cp_obj, cp_node, 'labelText', cache)
        if lbl and lbl not in merged:
            _append_unique(cparts, lbl)
        if sbs_node is not None:
            for tok in _read_tx_details(graph, sbs_obj, sbs_node, cache):
                _append_unique(cparts, tok)
        return tuple(merged), _merge_desc(description, dparts + cparts)

    # 2. ShipBrowserScreen sibling panels (explicit fields, empty-card promotion)
    if sbs_node is not None:
        sbs_txts = _read_refs_or_child_texts_batch(graph, sbs_obj, sbs_node, ('shipText', 'shipStatus'), cache, max_depth=2)
        for sfld in ('shipText', 'shipStatus'):
            st = sbs_txts.get(sfld)
            if st:
                _append_unique(merged if not merged else dparts, st)

        sbs_panels = _read_refs_or_child_nodes_batch(
            graph, sbs_obj, sbs_node,
            (
                'storedShipText', 'remoteShipPanel', 'inTransitShipPanel',
                'releaseImpoundedPanel', 'sellImpoundedPanel', 'sellShipPanel', 'shipStats',
            ),
            cache, max_depth=2,
        )
        panel_specs = (
            ('storedShipText', ('shipName', 'shipModelName', 'currentShip', 'locationThisStation')),
            ('remoteShipPanel', ('titleLabel', 'subtitleLabel', 'systemLabel', 'locationLabel', 'transferCostLabel', 'transferTimeLabel', 'hazardLevyBox')),
            ('inTransitShipPanel', ('systemLabel', 'locationLabel', 'locationThisStation', 'transferTimeLabel')),
            ('releaseImpoundedPanel', ('systemLabel', 'locationLabel', 'releaseCostLabel')),
            ('sellImpoundedPanel', ('shipValueLabel', 'impoundFeeLabel', 'sellValueLabel')),
            ('sellShipPanel', ('shipValueLabel',)),
        )
        panel_summary: list[str] = []
        for pname, pflds in panel_specs:
            p_vals = _read_panel_fields(graph, sbs_panels[pname], pflds, cache)
            for tok in p_vals:
                if all(''.join(m.split()).casefold() != ''.join(tok.split()).casefold() for m in merged):
                    _append_unique(panel_summary, tok)
        if not merged and panel_summary:
            merged.extend(panel_summary[:2])
            for tok in panel_summary[2:]:
                _append_unique(dparts, tok)
        else:
            for tok in panel_summary:
                _append_unique(dparts, tok)

        for tok in _read_tx_details(graph, sbs_obj, sbs_node, cache):
            _append_unique(dparts, tok)

        ss_obj, ss_node = sbs_panels['shipStats']
        if ss_node is not None:
            st_texts, _ = _collect_structured_texts(graph, ss_node, max_nodes=80)
        elif ss_obj is not None and isinstance(ss_obj.get('text'), str):
            tok = _clean_text_token(ss_obj['text'])
            st_texts = (tok,) if tok else ()
        else:
            st_texts = ()
        for tok in st_texts[:6]:
            _append_unique(dparts, tok)
        return tuple(merged), _merge_desc(description, dparts[:12])

    # 3. HomeScreen (stored ships list summary / storage capacity)
    hs = _find_ancestor(ancestors, classes=('HomeScreen',), names=('homeScreen',))
    if hs is not None:
        hs_node, _ = hs
        hs_obj = _safe_from_display(graph, hs_node)
        hs_txts = _read_refs_or_child_texts_batch(
            graph, hs_obj, hs_node, ('localStorageLabel', 'noStoredShipsMessage'), cache, max_depth=2,
        )
        if not merged and hs_txts.get('noStoredShipsMessage'):
            _append_unique(merged, hs_txts['noStoredShipsMessage'])
        if hs_txts.get('localStorageLabel') and (short_cls in _SHIP_CARD_CLASSES or not merged):
            _append_unique(dparts, hs_txts['localStorageLabel'])
    return tuple(merged), _merge_desc(description, dparts[:12])
