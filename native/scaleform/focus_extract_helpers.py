"""Extracted Outfitting control helpers and widget/screen gating helpers for focus_extract."""
from __future__ import annotations

import re
from typing import Any

from native.menu_discovery import DiscoveryPacket
from native.scaleform._i18n import _pick, _t
from native.scaleform.dom import _MODULE_CLASS_RE, _find_ancestor
from native.scaleform.focus_format import _clean_text_token
from native.scaleform.labels import _short_class_name
from native.scaleform.memory import _read_field_fast, _read_fields_fast, _read_string_field_fast
from native.scaleform.models import UISessionCache
from native.scaleform.screens.map_panels import _MAP_LHS_PANEL_CLASSES, _MAP_POPUP_CLASSES
from native.scaleform.screens.outfitting import _peek_shop_item_details, _peek_slots_screen_state
from native.scaleform.screens.outfitting_helpers import (
    _BARE_AMOUNT_RE,
    _format_outfitting_compatibility,
    _is_zero_transfer_time,
)


_MAP_POPUP_NAMES: tuple[str, ...] = (
    'addPopup',
    'bookmarkMangementPopup',
    'bookmarkManagementPopup',
    'colonisationManagementPopup',
    'constructionPopup',
    'operationsLoadingScreenPopup',
    'invitePopup',
)


def _should_peek_map_ui_context(
    node_name: str,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
) -> bool:
    """Return True iff MapUIApp context enrichment can match this node or its ancestors."""
    if node_name in (
        'bonusResultButton', 'searchResultsList', 'searchField', 'minSlider', 'maxSlider',
        'panelsViewStack', 'bookmarkList',
    ):
        return True
    if short_cls in ('SearchResultButton', 'BookmarkListPanelComponent', 'ViewStack'):
        return True
    if _find_ancestor(ancestors, classes=tuple(_MAP_POPUP_CLASSES), names=_MAP_POPUP_NAMES) is not None:
        return True
    if node_name in ('cargoMassSlider', 'jumpRouteFSDBoostSlider', 'localButton', 'destinationButton'):
        if _find_ancestor(ancestors, classes=('GMRouteSettingsComponent',)) is not None:
            return True
    if short_cls not in ('LHSMenuButton', 'RHSMenuButton', 'SearchResultButton') and node_name != 'bonusResultButton':
        for _anc_node, anc_cls in reversed(ancestors):
            anc_short = _short_class_name(anc_cls)
            if anc_short in _MAP_LHS_PANEL_CLASSES or anc_short.endswith('ComponentRHS'):
                return True
    return False


def _build_state_specs(
    short_cls: str,
    root_class: str | None,
    *,
    is_text_input: bool,
    extra_toggled: bool | None,
    extra_expanded: bool | None,
) -> tuple[tuple[str, str], ...]:
    """Build minimal AS3 state field specs gated on widget/screen and pre-resolved states."""
    specs: list[tuple[str, str]] = [('_enabled', 'boolean')]
    if root_class == 'StationMenu2App' and 'Button' in short_cls:
        specs.append(('_selectable', 'boolean'))
    if not is_text_input:
        if extra_toggled is None:
            specs.append(('_toggleable', 'boolean'))
            specs.append(('_toggled', 'boolean'))
        if extra_expanded is None:
            specs.append(('_expanded', 'boolean'))
    return tuple(specs)


def _extract_outfitting_shop_item(
    graph: DiscoveryPacket,
    obj: dict,
    texts: tuple[str, ...],
    description: str | None,
    ancestors: tuple[tuple[dict, str | None], ...],
    cache: UISessionCache | None,
) -> tuple[tuple[str, ...], str | None]:
    """Enrich Outfitting3App ShopItem with compatibility, pricing, transfer, and module stats."""
    if len(texts) >= 2 and re.fullmatch(r'\d+[A-Za-z]', texts[-1]):
        texts = (texts[-1],) + texts[:-1]
    mod_cls_txt = texts[0] if texts and _MODULE_CLASS_RE.match(texts[0]) else None
    expected_shop_name = next(
        (tok for tok in texts if not _MODULE_CLASS_RE.match(tok)),
        None,
    )
    details = _peek_shop_item_details(
        graph, ancestors, cache=cache, include_slot_info=True,
        expected_item_name=expected_shop_name,
    )
    cost_txt = details.get('cost')
    is_merc_item = _read_field_fast(graph, obj, '_isMercCoinsActive', 'boolean', cache)
    if cost_txt and is_merc_item is True and _BARE_AMOUNT_RE.match(cost_txt.strip()):
        cost_txt = _t('{} 머크 코인', '{} Merc Coins', cost_txt.strip())
    if cost_txt and cost_txt not in texts:
        texts = texts + (cost_txt,)
    compat_tags = _format_outfitting_compatibility(
        mod_cls_txt,
        slot_size=details.get('slot_size'),
        cost_text=(None if is_merc_item is True else details.get('cost')),
        credits_text=details.get('credits'),
        cost_desc=details.get('cost_desc'),
    )
    for tag in compat_tags:
        if tag not in texts:
            texts = texts + (tag,)
    slot_unavail = details.get('slot_unavailable')
    if slot_unavail:
        already_incompat = any(
            ('장착 불가' in t or 'Too large' in t or slot_unavail.lower() in t.lower())
            for t in texts
        )
        if not already_incompat:
            texts = texts + (slot_unavail,)
    elif details.get('slot_availability'):
        sa_txt = details['slot_availability']
        if sa_txt not in texts:
            texts = texts + (sa_txt,)
    stored_here_tok = any(t.strip().lower() == 'stored here' for t in texts)
    tr_time_val = details.get('transfer_time')
    redundant_local_storage = stored_here_tok and _is_zero_transfer_time(tr_time_val)
    if details.get('storage_system') and not redundant_local_storage:
        loc_tag = _t('보관 위치 {}', 'Stored at {}', details['storage_system'])
        if loc_tag not in texts:
            texts = texts + (loc_tag,)
    if tr_time_val and not redundant_local_storage:
        tt_tag = _t('이송 {}', 'Transfer {}', tr_time_val)
        if tt_tag not in texts:
            texts = texts + (tt_tag,)
    desc_chunks: list[str] = []
    if details.get('stats'):
        desc_chunks.append(_pick('스펙: ', 'Specs: ') + ', '.join(details['stats']))
    if details.get('extra'):
        desc_chunks.append(details['extra'])
    elif details.get('item_desc'):
        desc_chunks.append(details['item_desc'])
    if description and description not in desc_chunks:
        desc_chunks.append(description)
    if desc_chunks:
        description = '. '.join(desc_chunks)
    return texts, description


def _extract_outfitting_item_slot(
    graph: DiscoveryPacket,
    obj: dict,
    texts: tuple[str, ...],
    description: str | None,
    ancestors: tuple[tuple[dict, str | None], ...],
    cache: UISessionCache | None,
) -> dict[str, Any]:
    """Enrich Outfitting3App ItemSlot in normal or equip-module selection mode."""
    slot_fields = _read_fields_fast(
        graph, obj,
        (
            ('_slotID', 'int32'),
            ('_slotSize', 'int32'),
            ('_slotEnabled', 'boolean'),
            ('_itemID', 'int32'),
            ('_itemCategoryID', 'int32'),
            ('_equipItemID', 'int32'),
            ('_equipItemCategoryID', 'int32'),
        ),
        cache,
    )
    slot_id_raw = slot_fields.get('_slotID')
    outfitting_slot_id = slot_id_raw if (type(slot_id_raw) is int and slot_id_raw >= 0) else None
    slot_name_raw = _clean_text_token(_read_string_field_fast(graph, obj, '_slotName', cache))
    slot_size_raw = slot_fields.get('_slotSize')
    slot_enabled_raw = slot_fields.get('_slotEnabled')
    slot_disabled_raw = (
        _clean_text_token(_read_string_field_fast(graph, obj, '_slotDisabledText', cache))
        if slot_enabled_raw is False
        else None
    )
    slot_item_id = slot_fields.get('_itemID')
    slot_equip_item_id = slot_fields.get('_equipItemID')
    slot_equip_cat_id = slot_fields.get('_equipItemCategoryID')
    in_equip_mode = (
        (type(slot_equip_item_id) is int and slot_equip_item_id >= 0)
        or (type(slot_equip_cat_id) is int and slot_equip_cat_id >= 0)
    )
    known_normal_mode = (
        type(slot_equip_item_id) is int and slot_equip_item_id < 0
        and type(slot_equip_cat_id) is int and slot_equip_cat_id < 0
    )

    outfitting_slot_enabled: bool | None = None
    outfitting_slots_state: dict[str, Any] | None = None
    if in_equip_mode:
        slot_is_empty = type(slot_item_id) is int and slot_item_id < 0
        outfitting_slots_state = _peek_slots_screen_state(
            graph, ancestors, cache, need_item_title=(not slot_is_empty),
        )
        cur_mod_title = None if slot_is_empty else outfitting_slots_state.get('current_item_title')
        eq_action = outfitting_slots_state.get('equip_action_text')
        eq_disabled = outfitting_slots_state.get('equip_disabled_text')
        slot_cls_tok = (
            f'Class {slot_size_raw}'
            if (type(slot_size_raw) is int and slot_size_raw > 0)
            else next((t for t in texts if re.fullmatch(r'Class\s+\d+', t, re.IGNORECASE)), None)
        )
        rebuilt: list[str] = []
        if slot_name_raw and (not cur_mod_title or slot_name_raw.lower() not in cur_mod_title.lower()):
            rebuilt.append(slot_name_raw)
        if slot_cls_tok:
            rebuilt.append(slot_cls_tok)
        if slot_is_empty:
            rebuilt.append(_pick('비어 있음', 'Empty'))
            if slot_enabled_raw is False:
                rebuilt.append(slot_disabled_raw or eq_disabled or _pick('장착 불가', 'Incompatible'))
            else:
                rebuilt.append(_pick('장착 가능', 'Install here'))
            if slot_enabled_raw is not False and not description and eq_action:
                description = eq_action
        else:
            rebuilt.append(_t('현재 {}', 'Current {}', cur_mod_title) if cur_mod_title else _pick('점유됨', 'Occupied'))
            if slot_enabled_raw is False:
                rebuilt.append(slot_disabled_raw or eq_disabled or _pick('장착 불가', 'Incompatible'))
            else:
                rebuilt.append(_pick('교체', 'Replace'))
            if not description:
                s_chunks: list[str] = []
                if cur_mod_title:
                    slot_details = _peek_shop_item_details(
                        graph, ancestors, cache=cache, include_slot_info=False,
                        expected_item_name=None, only_panel='itemDetails',
                    )
                    if slot_details.get('stats'):
                        s_chunks.append(_pick('스펙: ', 'Specs: ') + ', '.join(slot_details['stats']))
                    if slot_details.get('extra'):
                        s_chunks.append(slot_details['extra'])
                    elif slot_details.get('item_desc'):
                        s_chunks.append(slot_details['item_desc'])
                if slot_enabled_raw is not False and eq_action and eq_action not in s_chunks:
                    s_chunks.append(eq_action)
                if s_chunks:
                    description = '. '.join(s_chunks)
        texts = tuple(rebuilt)
    else:
        slot_is_empty_normal = type(slot_item_id) is int and slot_item_id < 0
        if slot_is_empty_normal and len(texts) >= 2:
            cleaned_empty = tuple(t for t in texts if t.strip().lower() != 'browse')
            if cleaned_empty:
                texts = cleaned_empty
        if type(slot_size_raw) is int and slot_size_raw > 0:
            if not any(re.fullmatch(r'Class\s+\d+', t, re.IGNORECASE) for t in texts):
                texts = (f'Class {slot_size_raw}',) + texts
        prepended_slot_name = False
        if slot_name_raw and not any(slot_name_raw.lower() in t.lower() for t in texts):
            texts = (slot_name_raw,) + texts
            prepended_slot_name = True
        if slot_is_empty_normal and not any(('empty' in t.lower() or '비어' in t) for t in texts):
            texts = texts + (_pick('비어 있음', 'Empty'),)
        if slot_enabled_raw is False:
            if slot_disabled_raw:
                if not any(slot_disabled_raw.lower() in t.lower() for t in texts):
                    texts = texts + (slot_disabled_raw,)
            else:
                outfitting_slot_enabled = False
        if not description and not slot_is_empty_normal:
            expected_slot_mod = next(
                (
                    tok for tok in texts
                    if not re.fullmatch(r'Class\s+\d+', tok, re.IGNORECASE)
                    and not _MODULE_CLASS_RE.match(tok)
                    and (not prepended_slot_name or tok != slot_name_raw)
                    and tok != slot_disabled_raw
                ),
                None,
            )
            slot_details = _peek_shop_item_details(
                graph, ancestors, cache=cache, include_slot_info=False,
                expected_item_name=expected_slot_mod,
            )
            s_chunks = []
            if slot_details.get('stats'):
                s_chunks.append(_pick('스펙: ', 'Specs: ') + ', '.join(slot_details['stats']))
            if slot_details.get('extra'):
                s_chunks.append(slot_details['extra'])
            elif slot_details.get('item_desc'):
                s_chunks.append(slot_details['item_desc'])
            if s_chunks:
                description = '. '.join(s_chunks)

    return {
        'texts': texts,
        'description': description,
        'slot_enabled': outfitting_slot_enabled,
        'slot_id': outfitting_slot_id,
        'slots_state': outfitting_slots_state,
        'in_equip_mode': in_equip_mode,
        'known_normal_mode': known_normal_mode,
    }
