"""Outfitting3App label normalization, badge count, compatibility, and popup helpers."""
from __future__ import annotations

import re
from typing import Any

from elite_access.native_client import NativeReadError
from native.menu_discovery import DiscoveryPacket
from native.menu_watch_probe import PacketAnchorChanged
from native.scaleform._i18n import _pick, _t
from native.scaleform.as3_data import read_control_data_context
from native.scaleform.dom import (
    _GENERIC_COST_LABELS,
    _MODULE_CLASS_RE,
    _find_ancestor,
    _merge_desc,
    _parse_int_amount,
    _read_ref_or_child_node,
    _read_ref_or_child_text,
    _read_tooltip_item_texts,
    _safe_from_display,
)
from native.scaleform.focus_format import _clean_text_token
from native.scaleform.memory import _read_field_fast, _read_string_field_fast
from native.scaleform.models import UIReadAborted, UISessionCache


def _format_outfitting_compatibility(
    module_class_text: str | None,
    *,
    slot_size: int | None = None,
    cost_text: str | None = None,
    credits_text: str | None = None,
    cost_desc: str | None = None,
) -> tuple[str, ...]:
    """Build concise ship-slot compatibility & affordability tags for Outfitting ShopItem."""
    tags: list[str] = []
    mod_size: int | None = None
    if isinstance(module_class_text, str):
        m = _MODULE_CLASS_RE.match(module_class_text.strip())
        if m:
            mod_size = int(m.group(1))
    if slot_size is not None and mod_size is not None:
        if mod_size > slot_size:
            tags.append(_t('장착 불가 (슬롯 {} 초과)', 'Too large (exceeds slot {})', slot_size))
        elif mod_size < slot_size:
            tags.append(_t('장착 가능 (소형, 슬롯 {})', 'Fits (undersized, slot {})', slot_size))
        else:
            tags.append(_t('장착 가능 (슬롯 {})', 'Fits (slot {})', slot_size))

    cleaned_desc: str | None = None
    if isinstance(cost_desc, str):
        cand = ' '.join(cost_desc.split()).strip().rstrip(':')
        if cand and cand.lower() not in _GENERIC_COST_LABELS:
            cleaned_desc = cand

    cost_int = _parse_int_amount(cost_text)
    credits_int = _parse_int_amount(credits_text)
    insufficient_credits_tagged = False
    desc_has_insufficient = bool(cleaned_desc and 'insufficient' in cleaned_desc.lower())
    if cost_int is not None and credits_int is not None and cost_int > credits_int and not desc_has_insufficient:
        tags.append(_pick('크레딧 부족', 'Insufficient credits'))
        insufficient_credits_tagged = True

    if cleaned_desc and (not insufficient_credits_tagged or not desc_has_insufficient):
        tags.append(cleaned_desc)
    return tuple(tags)


_OUTFITTING_TITLE_CLASS_PREFIX_RE = re.compile(r'^\s*\d+[A-Za-z]\s+')
_OUTFITTING_TITLE_NOISE_RE = re.compile(r'\(\s*(?:loaned|pre-engineered)\s*\)', re.IGNORECASE)
_BARE_AMOUNT_RE = re.compile(r'^\d[\d,]*$')


def _normalize_outfitting_title(text: str | None) -> str:
    if not isinstance(text, str):
        return ''
    s = _OUTFITTING_TITLE_CLASS_PREFIX_RE.sub('', text.strip())
    s = _OUTFITTING_TITLE_NOISE_RE.sub('', s)
    return ' '.join(s.lower().split())


def _outfitting_panel_matches_focus(panel_title: str | None, expected_name: str | None) -> bool:
    """Return False when a sibling Outfitting details panel clearly belongs to a different module."""
    p_norm = _normalize_outfitting_title(panel_title)
    e_norm = _normalize_outfitting_title(expected_name)
    if not p_norm or not e_norm:
        return True
    if p_norm in e_norm or e_norm in p_norm:
        return True
    p_tokens = {tok for tok in re.findall(r'[a-z0-9]{2,}', p_norm)}
    e_tokens = {tok for tok in re.findall(r'[a-z0-9]{2,}', e_norm)}
    return bool(p_tokens and e_tokens and (p_tokens <= e_tokens or e_tokens <= p_tokens))


def _parse_positive_count(raw: Any) -> int | None:
    if type(raw) is int:
        return raw if raw > 0 else None
    if isinstance(raw, str):
        cleaned = raw.strip().replace(',', '')
        if cleaned.isdigit():
            val = int(cleaned)
            return val if val > 0 else None
    return None


def _format_outfitting_badge_counts(
    *,
    stored: Any = None,
    credits: Any = None,
    merc: Any = None,
) -> tuple[str, ...]:
    """Format Outfitting Stored / Credits / Merc Coin badge counts with explicit KO/EN labels."""
    tags: list[str] = []
    s_val = _parse_positive_count(stored)
    c_val = _parse_positive_count(credits)
    m_val = _parse_positive_count(merc)
    if s_val is not None:
        tags.append(_t('보관 {}', '{} stored', s_val))
    if c_val is not None:
        tags.append(_t('크레딧 {}', '{} for credits', c_val))
    if m_val is not None:
        tags.append(_t('머크 코인 {}', '{} for Merc Coins', m_val))
    return tuple(tags)


def _read_visible_container_count(
    graph: DiscoveryPacket,
    parent_node: dict | None,
    container_name: str,
    field_name: str,
) -> str | None:
    """Read a numeric badge text from a visible skin container (e.g. balanceFieldContainer)."""
    if parent_node is None:
        return None
    queue: list[tuple[dict, int]] = [(parent_node, 0)]
    seen: set[int] = set()
    target_node: dict | None = None
    while queue and len(seen) < 48:
        cur, depth = queue.pop(0)
        addr = cur['address']
        if addr in seen or cur.get('own_visible') is False:
            continue
        seen.add(addr)
        cname = cur.get('name') or ''
        if cname == container_name:
            target_node = cur
            break
        if cname == field_name and target_node is None:
            target_node = cur
        if cur.get('kind') == 'container' and depth < 4:
            try:
                children = graph.menu.children(cur)[:12]
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                children = ()
            for ch in children:
                if ch['address'] not in seen:
                    queue.append((ch, depth + 1))
    if target_node is None or target_node.get('own_visible') is False:
        return None
    if target_node.get('kind') == 'text':
        try:
            return _clean_text_token(graph.menu.text(target_node))
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return None
    q2: list[tuple[dict, int]] = [(target_node, 0)]
    seen2: set[int] = set()
    while q2 and len(seen2) < 16:
        cur, d = q2.pop(0)
        addr = cur['address']
        if addr in seen2 or cur.get('own_visible') is False:
            continue
        seen2.add(addr)
        if cur.get('kind') == 'text':
            try:
                tok = _clean_text_token(graph.menu.text(cur))
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                tok = None
            if tok and tok.replace(',', '').isdigit():
                return tok
        elif cur.get('kind') == 'container' and d < 3:
            try:
                children2 = graph.menu.children(cur)[:8]
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                children2 = ()
            for ch in children2:
                if ch['address'] not in seen2:
                    q2.append((ch, d + 1))
    return None


def _read_outfitting_group_or_category_texts(
    graph: DiscoveryPacket,
    node: dict,
    obj: dict,
    short_cls: str,
    texts: tuple[str, ...],
    cache: UISessionCache | None,
) -> tuple[str, ...]:
    """Normalize Outfitting ShopGroupButton / ShopCategoryItem badge counts with explicit labels."""
    if short_cls == 'ShopCategoryItem':
        item_name = _clean_text_token(_read_string_field_fast(graph, obj, '_itemName', cache))
        owned = _read_field_fast(graph, obj, '_ownedItemCount', 'int32', cache)
        bal = _clean_text_token(_read_string_field_fast(graph, obj, '_balanceCountValue', cache))
        merc = _clean_text_token(_read_string_field_fast(graph, obj, '_mercCoinsCountValue', cache))
        if owned is None:
            owned = _read_visible_container_count(graph, node, 'ownedItemCount', 'readout')
        if bal is None:
            bal = _read_visible_container_count(graph, node, 'balanceFieldContainer', 'balanceFieldText')
        if merc is None:
            merc = _read_visible_container_count(graph, node, 'mercCoinsFieldContainer', 'mercCoinsFieldText')
        badges = _format_outfitting_badge_counts(stored=owned, credits=bal, merc=merc)
        non_num = tuple(t for t in texts if not t.replace(',', '').isdigit())
        label = item_name or (non_num[0] if non_num else None)
        if label and badges:
            extra_non_num = tuple(t for t in non_num if t != label)
            return (label,) + extra_non_num + badges
        if non_num:
            num_only = tuple(t for t in texts if t.replace(',', '').isdigit())
            return non_num + num_only
        if label:
            return (label,)
        return texts

    if short_cls == 'ShopGroupButton':
        stored = _read_visible_container_count(graph, node, 'storedFieldContainer', 'storedField')
        bal = _read_visible_container_count(graph, node, 'balanceFieldContainer', 'balanceField')
        merc = _read_visible_container_count(graph, node, 'mercCoinsFieldContainer', 'mercCoinsField')
        badges = _format_outfitting_badge_counts(stored=stored, credits=bal, merc=merc)
        non_num = tuple(t for t in texts if not t.replace(',', '').isdigit())
        if non_num and badges:
            return non_num + badges
        if len(texts) >= 2:
            num_only = tuple(t for t in texts if t.replace(',', '').isdigit())
            if non_num and num_only:
                return non_num + num_only
    return texts


_OUTFITTING_INLINE_ICON_RE = re.compile(r'\[(?:clock|timer|icon|credits?|arx)\]\s*', re.IGNORECASE)
_OUTFITTING_ZERO_TIME_RE = re.compile(r'^0+(?:\s*(?:min|mins|minute|minutes|m|sec|secs|s))?$', re.IGNORECASE)


def _clean_outfitting_transfer_time(raw: str | None) -> str | None:
    """Strip inline Scaleform icon tokens such as '[clock]' from Outfitting transfer time strings."""
    if not isinstance(raw, str):
        return None
    cleaned = _OUTFITTING_INLINE_ICON_RE.sub('', raw)
    cleaned = ' '.join(cleaned.split()).strip()
    return cleaned or None


def _is_zero_transfer_time(text: str | None) -> bool:
    return bool(isinstance(text, str) and _OUTFITTING_ZERO_TIME_RE.fullmatch(text.strip()))


def _peek_outfitting_group_label(
    graph: DiscoveryPacket,
    ancestors: tuple[tuple[dict, str | None], ...],
    cache: UISessionCache | None,
    *,
    btn_obj: dict | None = None,
) -> tuple[str, ...]:
    """Peek Outfitting3App SlotsScreen.groupMenuItemTooltip / groupName before ICON_CLASS_LABELS."""
    slots = _find_ancestor(ancestors, classes=('SlotsScreen',), names=('slotsScreen',))
    if slots is not None:
        slots_node, _ = slots
        slots_obj = _safe_from_display(graph, slots_node)
        tip_obj, tip_node = _read_ref_or_child_node(
            graph, slots_obj, slots_node, 'groupMenuItemTooltip', cache, max_depth=4,
        )
        if tip_obj is not None or tip_node is not None:
            tip_texts = _read_tooltip_item_texts(graph, tip_obj, tip_node, cache)
            if tip_texts:
                return tip_texts
        grp_txt = _read_ref_or_child_text(graph, slots_obj, slots_node, 'groupName', cache, max_depth=3)
        if grp_txt:
            return (grp_txt,)
    if btn_obj is not None:
        dc = read_control_data_context(graph, btn_obj, cache)
        for dk in ('label', 'title', 'tooltip'):
            dv = _clean_text_token(dc.get(dk))
            if dv:
                return (dv,)
    return ()


def _peek_outfitting_popup_context(
    graph: DiscoveryPacket,
    node: dict,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    texts: tuple[str, ...],
    description: str | None,
    cache: UISessionCache | None,
) -> tuple[tuple[str, ...], str | None]:
    """Extract Outfitting3App ShopItemPopup, EquippedItemPopup, and StoreMultiplePopup details & warnings."""
    sip = _find_ancestor(ancestors, classes=('ShopItemPopup',))
    if sip is not None:
        p_node, _ = sip
        p_obj = _safe_from_display(graph, p_node)
        tip = _read_ref_or_child_text(graph, p_obj, p_node, 'tooltipLabel', cache)
        merged = list(texts)
        if tip and not merged:
            merged.append(tip)
        dparts: list[str] = []
        if tip and tip not in merged:
            dparts.append(tip)
        mcls = _read_ref_or_child_text(graph, p_obj, p_node, 'moduleClass', cache)
        mname = _read_ref_or_child_text(graph, p_obj, p_node, 'itemName', cache)
        if mcls and mname:
            dparts.append(f'{mcls} {mname}')
        elif mname:
            dparts.append(mname)
        for wfld in ('warning', 'sellModuleWarning'):
            wt = _read_ref_or_child_text(graph, p_obj, p_node, wfld, cache)
            if wt and wt not in dparts:
                dparts.append(wt)
        ssi_obj, ssi_node = _read_ref_or_child_node(graph, p_obj, p_node, 'selectedSlotInfo', cache, max_depth=3)
        if ssi_obj is not None or ssi_node is not None:
            for sfld in ('warningLabel', 'replacingLabel', 'moduleClassLabel', 'moduleNameLabel', 'storeEquippedLabel', 'sellPriceLabel'):
                st = _read_ref_or_child_text(graph, ssi_obj, ssi_node, sfld, cache, max_depth=2)
                if st and st not in dparts:
                    dparts.append(st)
        return tuple(merged), _merge_desc(description, dparts)

    eip = _find_ancestor(ancestors, classes=('EquippedItemPopup',))
    if eip is not None:
        p_node, _ = eip
        p_obj = _safe_from_display(graph, p_node)
        tip = _read_ref_or_child_text(graph, p_obj, p_node, 'tooltipLabel', cache)
        merged = list(texts)
        if tip and not merged:
            merged.append(tip)
        dparts = []
        if tip and tip not in merged:
            dparts.append(tip)
        mcls = _read_ref_or_child_text(graph, p_obj, p_node, 'moduleClass', cache)
        mname = _read_ref_or_child_text(graph, p_obj, p_node, 'itemName', cache)
        if mcls and mname:
            dparts.append(f'{mcls} {mname}')
        elif mname:
            dparts.append(mname)
        for wfld in ('warning1', 'warning2', 'itemDescription'):
            wt = _read_ref_or_child_text(graph, p_obj, p_node, wfld, cache)
            if wt and wt not in dparts:
                dparts.append(wt)
        return tuple(merged), _merge_desc(description, dparts)

    smp = _find_ancestor(ancestors, classes=('StoreMultiplePopup',))
    if smp is not None:
        p_node, _ = smp
        p_obj = _safe_from_display(graph, p_node)
        dparts = []
        for fld in ('notification', 'lowerLimit'):
            ft = _read_ref_or_child_text(graph, p_obj, p_node, fld, cache)
            if ft and ft not in texts and ft not in dparts:
                dparts.append(ft)
        return texts, _merge_desc(description, dparts)

    return texts, description
