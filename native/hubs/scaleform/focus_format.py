"""Focus text sanitization, semantic ordering, and bilingual speech formatting."""
from __future__ import annotations

import html
import re
from typing import Any

from native.core.frontier_tokens import clean_frontier_text
from native.hubs.scaleform._i18n import _ordinal_text, _pick, _position_text, _t
from native.hubs.scaleform.labels import (
    POPUP_LABELS,
    SECTION_LABELS,
    _FRONTIER_CONN_STATUS,
    _control_fallback_label,
    _is_stepper_class,
    _short_class_name,
)
from native.hubs.scaleform.models import UIFocusSnapshot


def _resolve_section_or_popup_with_keys(
    node_name: str | None,
    cls_name: str | None,
    *,
    root_class: str | None = None,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Resolve (section_key, section_label, popup_key, popup_label) dynamically."""
    short_cls = _short_class_name(cls_name)
    if root_class == 'ChatWindowApp':
        if node_name == 'dialogPanel' or short_cls == 'DialogPanelShim':
            return None, None, 'DialogPanelShim', POPUP_LABELS['DialogPanelShim']
        if node_name == 'optionsPanel' or short_cls == 'OptionsPanel':
            return 'optionsPanel', 'Comms Options', None, None
    for key in (node_name, short_cls):
        if key and key in POPUP_LABELS:
            return None, None, key, POPUP_LABELS[key]
    if root_class == 'StationMenu2App' and (node_name == 'statusPanel' or short_cls == 'StatusPanel'):
        return None, None, None, None
    for key in (node_name, short_cls):
        if key and key in SECTION_LABELS:
            return key, SECTION_LABELS[key], None, None
    return None, None, None, None


def _resolve_section_or_popup(
    node_name: str | None,
    cls_name: str | None,
    *,
    root_class: str | None = None,
) -> tuple[str | None, str | None]:
    _sk, sec_lbl, _pk, pop_lbl = _resolve_section_or_popup_with_keys(
        node_name, cls_name, root_class=root_class,
    )
    return sec_lbl, pop_lbl


def _looks_like_description_sentence(text: str) -> bool:
    if len(text) >= 48:
        return True
    return len(text) >= 28 and ' ' in text and text.endswith(('.', '!', '?'))


def _text_priority(field_name: str, text: str) -> int:
    low = (field_name or '').lower()
    if any(k in low for k in (
        'desc', 'body', 'detail', 'tooltip', 'summary', 'blurb', 'copy',
        'help', 'hint', 'caption', 'flavor', 'flavour', 'lore',
    )):
        return 3
    # Keep button/row titles (labelField, e.g. inbox subject lines) ahead of date/distance
    # unless they are full multi-clause sentences ending in punctuation or very long.
    if low == 'labelfield' and len(text) < 80 and not text.endswith(('.', '!', '?')):
        return 0
    if _looks_like_description_sentence(text):
        return 3
    if low.startswith(('date', 'time')) or any(k in low for k in ('dist', 'secondary', 'sub', 'unit', 'timestamp')):
        return 2
    if any(k in low for k in ('title', 'header', 'name', 'label')):
        return 0
    if any(k in low for k in ('val', 'primary', 'key', 'status', 'info', 'priority')):
        return 1
    return 1


_SCALEFORM_BREAK_HTML_RE = re.compile(
    r'<(?:br\s*/?|/?(?:p|li|div)(?:\s+[^<>]*)?)>',
    re.IGNORECASE,
)
_SCALEFORM_INLINE_HTML_RE = re.compile(
    r'</?(?:font|b|i|u|a|img|span|textformat|tab|strong|em)(?:\s+[^<>]*)?/?>',
    re.IGNORECASE,
)
_SCALEFORM_ICON_GLYPH_TOKEN_RE = re.compile(
    r'\[(?:StoreNew|quoteLeft|quoteRight|(?:x360|xb1|ps4|x52|hts4)[A-Za-z0-9_+-]+)\]'
)
def _sanitize_scaleform_text(raw: Any, *, drop_symbols: bool = True) -> str | None:
    """Strip Scaleform HTML markup and unresolved Frontier localization expressions."""
    if not isinstance(raw, str) or '\0' in raw:
        return None
    text = raw
    if '<' in text:
        text = _SCALEFORM_BREAK_HTML_RE.sub(' ', text)
        text = _SCALEFORM_INLINE_HTML_RE.sub('', text)
    if '&' in text:
        text = html.unescape(text)
    if '[' in text:
        text = _SCALEFORM_ICON_GLYPH_TOKEN_RE.sub(' ', text)
    norm = clean_frontier_text(text.replace('\r\n', '\n').replace('\r', '\n'))
    if not norm or norm.startswith('$'):
        return None
    if drop_symbols and norm in {'<', '>', '|', '•', '·'}:
        return None
    return norm


def _clean_text_token(raw: Any) -> str | None:
    return _sanitize_scaleform_text(raw, drop_symbols=True)


def _order_and_clean_texts(named_texts: list[tuple[str, str]]) -> tuple[tuple[str, ...], str | None]:
    """Order texts semantically (name/label before distance/value) and separate long descriptions."""
    indexed: list[tuple[int, int, str, str]] = []
    for idx, (fname, raw) in enumerate(named_texts):
        norm = _sanitize_scaleform_text(raw, drop_symbols=True)
        if not norm:
            continue
        indexed.append((_text_priority(fname, norm), idx, fname, norm))

    indexed.sort(key=lambda item: (item[0], item[1]))
    primary: list[str] = []
    desc_parts: list[str] = []
    seen: set[str] = set()
    for prio, _idx, _fname, norm in indexed:
        if norm in seen:
            continue
        seen.add(norm)
        if prio == 3 and (primary or _looks_like_description_sentence(norm)):
            desc_parts.append(norm)
        else:
            primary.append(norm)

    description = ' '.join(desc_parts) if desc_parts else None
    if not primary and description:
        return (description,), None
    return tuple(primary), description


# Bilingual permanent-ship-loss guard token prepended to DeathInsuranceMenu2App focus texts.
_REBUY_LOSS_WARNINGS = frozenset({
    '경고: 기존 함선 영구 손실 위험',
    'Warning: permanent loss of current ship',
})


def _mission_count_texts(texts: tuple[str, ...]) -> tuple[str, ...]:
    """'All', '3', '/55' is 3 of 55. Without a filter both numbers are the same and one is enough."""
    if len(texts) < 3 or not texts[1].isdigit() or not texts[2].startswith('/') or not texts[2][1:].isdigit():
        return texts
    count, total = texts[1], texts[2][1:]
    return (texts[0], count if count == total else _t('{1}개 중 {0}', '{} of {}', count, total), *texts[3:])


def _same_map_list_meta(obs: UIFocusSnapshot, prev_obs: Any) -> bool:
    cur_meta = getattr(obs, 'map_focus_meta', None)
    prev_meta = getattr(prev_obs, 'map_focus_meta', None)
    if cur_meta is None and prev_meta is None:
        return True
    if not isinstance(cur_meta, dict) or not isinstance(prev_meta, dict):
        return False
    return (
        cur_meta.get('zone') == prev_meta.get('zone')
        and cur_meta.get('subzone') == prev_meta.get('subzone')
        and cur_meta.get('group_index') == prev_meta.get('group_index')
    )


def _format_list_boundary_cue(
    obs: UIFocusSnapshot,
    prev_obs: Any,
    *,
    full: bool,
    same_root: bool,
    same_section: bool,
    same_popup: bool,
    is_text_input: bool,
    list_count: int,
) -> str | None:
    """Return a concise boundary or wrap-around cue when navigating inside one list."""
    if full or prev_obs is None or not (same_root and same_section and same_popup):
        return None
    if is_text_input or bool(getattr(prev_obs, 'is_text_input', False)):
        return None
    if getattr(prev_obs, 'screen_kind', None) != getattr(obs, 'screen_kind', None):
        return None
    if getattr(prev_obs, 'section_label', None) != getattr(obs, 'section_label', None):
        return None
    if not _same_map_list_meta(obs, prev_obs):
        return None

    cur_idx = getattr(obs, 'focused_index', None)
    prev_idx = getattr(prev_obs, 'focused_index', None)
    prev_count = getattr(prev_obs, 'list_count', None)
    if (
        type(cur_idx) is not int
        or type(prev_idx) is not int
        or type(prev_count) is not int
        or list_count < 2
        or prev_count != list_count
        or not (0 <= prev_idx < list_count)
        or not (0 <= cur_idx < list_count)
        or prev_idx == cur_idx
    ):
        return None

    last_idx = list_count - 1
    if list_count >= 3:
        if prev_idx == last_idx and cur_idx == 0:
            return _pick('처음으로 돌아감', 'wrapped to first')
        if prev_idx == 0 and cur_idx == last_idx:
            return _pick('마지막으로 돌아감', 'wrapped to last')
    if cur_idx == 0:
        return _pick('첫 항목', 'first item')
    if cur_idx == last_idx:
        return _pick('마지막 항목', 'last item')
    return None


def format_ui_focus(obs: UIFocusSnapshot, *,
                    prev_obs: UIFocusSnapshot | None = None,
                    full: bool = False,
                    verbosity: str = 'normal') -> str:
    """Format a verified UIFocusSnapshot into concise, natural NVDA speech."""
    parts: list[str] = []
    same_root = (
        prev_obs is not None
        and prev_obs.root_class == obs.root_class
        and prev_obs.screen_label == obs.screen_label
    )
    same_section = same_root and prev_obs.section_name == obs.section_name and not (
        # A cockpit tab or MapUIApp drawer can keep one section_name while its label changes.
        obs.screen_kind in ('cockpit_panel', 'map_ui')
        and prev_obs.section_label and obs.section_label
        and prev_obs.section_label != obs.section_label
    )
    same_popup = same_root and prev_obs.popup_label == obs.popup_label

    # Concise live-typing echo when staying inside the same focused text input control:
    # speak the updated value (or 'Empty') plus any newly appearing validation warnings
    # without repeating the screen header, prompt, or role on every keystroke.
    is_ti = bool(getattr(obs, 'is_text_input', False))
    same_text_input = (
        not full
        and is_ti
        and prev_obs is not None
        and bool(getattr(prev_obs, 'is_text_input', False))
        and same_root
        and same_section
        and same_popup
        and prev_obs.control_name == obs.control_name
        and prev_obs.control_class == obs.control_class
    )
    if same_text_input:
        empty_tok = _pick('비어 있음', 'Empty')
        cur_val = obs.input_value if isinstance(obs.input_value, str) and obs.input_value.strip() else None
        prev_val = prev_obs.input_value if isinstance(prev_obs.input_value, str) and prev_obs.input_value.strip() else None
        cur_editing = bool(getattr(obs, 'is_editing', False))
        prev_editing = bool(getattr(prev_obs, 'is_editing', False))
        prev_texts = set(prev_obs.texts)
        val_display = cur_val or empty_tok
        if cur_editing and not prev_editing:
            parts.append(_pick('편집 중', 'Editing'))
            if cur_val != prev_val:
                parts.append(val_display)
        elif not cur_editing and prev_editing:
            parts.append(_pick('편집 종료', 'Editing finished'))
            parts.append(val_display)
        elif cur_val != prev_val:
            parts.append(val_display)
        for tok in obs.texts:
            if tok and tok not in prev_texts and tok != val_display and tok != empty_tok:
                parts.append(tok)
        if obs.description and obs.description != prev_obs.description:
            parts.append(obs.description)
        if not parts:
            parts.append(val_display)
        return ', '.join(part for part in parts if part)

    # Companion stepper/slider tick fast-path: when focus stays locked on the same button
    # (e.g. Cancel/Confirm) and only companion_texts updated, speak only the updated values.
    cur_comp = tuple(getattr(obs, 'companion_texts', ()) or ())
    prev_comp = tuple(getattr(prev_obs, 'companion_texts', ()) or ()) if prev_obs is not None else ()
    prev_has_control = prev_obs is not None and hasattr(prev_obs, 'control_name') and hasattr(prev_obs, 'control_class')
    if (
        not full
        and cur_comp
        and prev_has_control
        and cur_comp != prev_comp
        and same_root
        and same_section
        and same_popup
        and getattr(prev_obs, 'control_name', None) == obs.control_name
        and getattr(prev_obs, 'control_class', None) == obs.control_class
        and getattr(prev_obs, 'texts', None) == obs.texts
        and getattr(prev_obs, 'enabled', None) == obs.enabled
        and getattr(prev_obs, 'focused_index', None) == obs.focused_index
        and getattr(prev_obs, 'toggled', None) == obs.toggled
        and getattr(prev_obs, 'expanded', None) == obs.expanded
    ):
        prev_comp_keys = {''.join(t.split()).casefold() for t in prev_comp}
        delta_comp = [t for t in cur_comp if ''.join(t.split()).casefold() not in prev_comp_keys]
        spoken = delta_comp if delta_comp else list(cur_comp)
        return ', '.join(t for t in spoken if t)

    if (
        not full
        and same_root
        and prev_obs is not None
        and obs.root_class == 'MapUIApp'
        and obs.control_name == 'map_selection'
        and getattr(prev_obs, 'control_name', None) != 'map_selection'
    ):
        parts.append(_pick('3D 지도', '3D map'))

    # Fire Groups: the last two texts are the group and what the cell holds. Changing the focused
    # cell says only what is new, such as "secondary fire".
    is_fire_group = _short_class_name(obs.control_class) == 'FireGroupSelector'
    if (
        not full and is_fire_group and same_root and same_section and same_popup
        and (prev_obs.control_name, prev_obs.control_class, prev_obs.focused_index)
        == (obs.control_name, obs.control_class, obs.focused_index)
        and len(prev_obs.texts) == len(obs.texts) and prev_obs.texts[:-2] == obs.texts[:-2]
        and prev_obs.texts[-1] != obs.texts[-1]
    ):
        return ', '.join(obs.texts[-2:] if prev_obs.texts[-2] != obs.texts[-2] else obs.texts[-1:])

    if full or not same_root:
        if obs.screen_label:
            parts.append(obs.screen_label)
        if obs.section_label:
            parts.append(obs.section_label)
        if obs.popup_label:
            parts.append(obs.popup_label)
    elif not same_popup:
        if obs.popup_label:
            parts.append(obs.popup_label)
        elif obs.section_label:
            parts.append(obs.section_label)
    elif not same_section and obs.section_label:
        parts.append(obs.section_label)

    # Rebuy/Redeploy: the permanent-ship-loss warning and the shared charges description are
    # spoken on screen entry; while arrowing between buttons of the same screen, read only the
    # focused control (full repeat still re-reads everything).
    rebuy_repeat = (
        not full
        and obs.root_class == 'DeathInsuranceMenu2App'
        and same_root
        and same_popup
        and prev_obs is not None
    )
    shown_texts = obs.texts
    if rebuy_repeat and obs.texts and prev_obs.texts and obs.texts[0] == prev_obs.texts[0] \
            and obs.texts[0] in _REBUY_LOSS_WARNINGS:
        shown_texts = obs.texts[1:]

    if is_ti:
        role_tok = _pick('텍스트 입력창', 'Text input')
        edit_tok = _pick('편집 중', 'Editing') if bool(getattr(obs, 'is_editing', False)) else None
        empty_tok = _pick('비어 있음', 'Empty')
        cur_val = obs.input_value if isinstance(obs.input_value, str) and obs.input_value.strip() else None
        val_display = cur_val or empty_tok
        if obs.texts:
            first_tok = obs.texts[0]
            first_is_value = (
                first_tok == val_display
                or first_tok == empty_tok
                or (cur_val is None and first_tok in ('검색창 비어 있음', 'Search field empty'))
            )
            if first_is_value:
                parts.append(role_tok)
                if edit_tok:
                    parts.append(edit_tok)
                parts.extend(obs.texts)
            else:
                parts.append(first_tok)
                parts.append(role_tok)
                if edit_tok:
                    parts.append(edit_tok)
                parts.extend(obs.texts[1:])
        else:
            parts.append(role_tok)
            if edit_tok:
                parts.append(edit_tok)
            parts.append(val_display)
    elif shown_texts:
        cur_meta = getattr(obs, 'map_focus_meta', None)
        prev_meta = getattr(prev_obs, 'map_focus_meta', None) if prev_obs is not None else None
        if (
            not full
            and obs.root_class == 'MapUIApp'
            and isinstance(cur_meta, dict)
            and isinstance(prev_meta, dict)
            and cur_meta.get('subzone') == 'left_level0'
            and prev_meta.get('subzone') == 'left_level0'
        ):
            g_idx = cur_meta.get('group_index')
            g_cnt = cur_meta.get('group_count')
            prev_g_idx = prev_meta.get('group_index')
            has_prefix = (
                len(shown_texts) >= 2
                and (
                    shown_texts[0].casefold() == 'map mode'
                    or (bool(prev_obs.texts) and shown_texts[0] == prev_obs.texts[0])
                )
            )
            if (
                type(g_idx) is int
                and type(g_cnt) is int
                and g_cnt >= 2
                and type(prev_g_idx) is int
                and g_idx != prev_g_idx
                and not has_prefix
            ):
                parts.append(_t('그룹 {}/{}', 'Group {} of {}', g_idx + 1, g_cnt))
        parts.extend(_mission_count_texts(shown_texts) if _short_class_name(obs.control_class) == 'MissionCategoryButton'
                     else shown_texts)
    else:
        fb_lbl = _control_fallback_label(
            obs.control_name, root_class=obs.root_class, section_name=obs.section_name,
        )
        if fb_lbl:
            parts.append(fb_lbl)

    if cur_comp:
        existing_keys = {''.join(p.split()).casefold() for p in parts if isinstance(p, str)}
        for ctok in cur_comp:
            ck = ''.join(ctok.split()).casefold()
            if ctok and ck not in existing_keys:
                existing_keys.add(ck)
                parts.append(ctok)

    if obs.expanded is not None:
        parts.append(_pick('펼쳐짐', 'expanded') if obs.expanded else _pick('접힘', 'collapsed'))
    if obs.toggled is True:
        parts.append(_pick('선택됨', 'selected'))
    elif obs.toggled is False:
        parts.append(_pick('선택 해제됨', 'not selected'))
    if obs.enabled is False:
        parts.append(_pick('사용할 수 없음', 'unavailable'))
    if type(obs.focused_index) is int and obs.focused_index >= 0 and not is_fire_group:
        list_count = getattr(obs, 'list_count', None)
        if type(list_count) is int and list_count >= 1 and obs.focused_index < list_count:
            parts.append(_position_text(obs.focused_index + 1, list_count))
            boundary_cue = _format_list_boundary_cue(
                obs,
                prev_obs,
                full=full,
                same_root=same_root,
                same_section=same_section,
                same_popup=same_popup,
                is_text_input=is_ti,
                list_count=list_count,
            )
            if boundary_cue:
                parts.append(boundary_cue)
        else:
            parts.append(_ordinal_text(obs.focused_index + 1))

    # TradeCargoMenu2App BuySellPopup stockStepper: while stepping quantity (0 -> 1 -> ... -> N),
    # omit the unchanged commodity title on subsequent ticks so counting stays responsive.
    if (
        not full
        and obs.root_class == 'TradeCargoMenu2App'
        and obs.popup_label is not None
        and same_root
        and same_popup
        and prev_obs is not None
        and prev_obs.control_name == obs.control_name
        and _is_stepper_class(_short_class_name(obs.control_class))
        and obs.texts
        and prev_obs.texts
        and obs.texts[0] == prev_obs.texts[0]
        and len(obs.texts) >= 2
        and parts
        and parts[0] == obs.texts[0]
    ):
        parts.pop(0)

    # A row of the Commodities Market is short. Repeating it on request adds what the details beside it say.
    generic_desc_in_reader = False
    if full and obs.root_class == 'TradeCargoMenu2App' and _short_class_name(obs.control_class) == 'MarketItem':
        parts.extend(obs.reader_lines)
    elif full and obs.screen_kind == 'generic_ui' and obs.reader_lines:
        existing_low = {''.join(p.split()).casefold() for p in parts if isinstance(p, str)}
        desc_key = ''.join(obs.description.split()).casefold() if obs.description else None
        for rline in obs.reader_lines:
            rkey = ''.join(rline.split()).casefold()
            if rline and rkey not in existing_low:
                existing_low.add(rkey)
                parts.append(rline)
                if desc_key and rkey == desc_key:
                    generic_desc_in_reader = True

    if obs.description and not generic_desc_in_reader:
        skip_same_dialog_body = (
            not full
            and (
                obs.screen_kind == 'dialog'
                or rebuy_repeat
                # New Commander wizard & generic split sections: a section's shared summary is
                # spoken once per section, not repeated on every item inside that section.
                or (obs.screen_kind in ('commander_creation', 'generic_ui') and same_section)
            )
            and same_root
            and same_popup
            and prev_obs is not None
            and prev_obs.description == obs.description
        )
        skip_outfitting_stat_wall = (
            not full
            and verbosity != 'verbose'
            and obs.root_class == 'Outfitting3App'
            and _short_class_name(obs.control_class) in ('ShopItem', 'ItemSlot')
        )
        skip_same_station_popup_body = (
            not full
            and obs.root_class in ('Outfitting3App', 'TradeCargoMenu2App', 'CockpitExternalPanelApp')
            and obs.popup_label is not None
            and same_root
            and same_popup
            and prev_obs is not None
            and prev_obs.description == obs.description
            # Landing on the Details text area reads it; only its buttons stay short.
            and not (
                obs.root_class == 'CockpitExternalPanelApp'
                and _short_class_name(obs.control_class) == 'ScrollPane'
            )
        )
        is_market_concise = (
            not full
            and verbosity != 'verbose'
            and obs.root_class == 'TradeCargoMenu2App'
            and (
                _short_class_name(obs.control_class) == 'MarketItem'
                or obs.control_name == 'paneContents'
            )
        )
        if is_market_concise:
            if _short_class_name(obs.control_class) == 'MarketItem':
                for clause in (c.strip() for c in re.split(r',\s+', obs.description)):
                    if not clause or len(clause) > 64:
                        continue
                    cl = clause.lower()
                    if any(k in cl for k in (
                        'mission', 'illicit', 'prohibited', 'stolen', 'illegal',
                        'profit', 'rare', '임무', '불법', '도난', '수익',
                    )):
                        if clause not in parts:
                            parts.append(clause)
        elif not skip_same_dialog_body and not skip_outfitting_stat_wall and not skip_same_station_popup_body:
            desc = obs.description
            if _FRONTIER_CONN_STATUS in desc:
                parts.append(_FRONTIER_CONN_STATUS)
                desc = desc.replace(_FRONTIER_CONN_STATUS, '').strip()
            if desc:
                parts.append(_t('설명: {}', 'Description: {}', desc))

    return ', '.join(part for part in parts if part)
