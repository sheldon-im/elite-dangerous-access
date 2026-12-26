"""Generic split-screen section heading, companion detail panel, and list-count readers.

Provides Outfitting/Market-grade spatial orientation for any unregistered ``generic_ui``
Scaleform screen without app-specific hardcoding:
1. Discovers live section headings from enclosing vertical containers (direct preceding
   header sibling) and aligned multi-column ``HBox`` header/body rows, with semantic
   split-pane fallback (e.g. ``RightPanel`` -> Right panel).
2. Reads matching sibling split-pane details (e.g. ``rightPanel`` / ``VDataPane``) with
   fail-closed focus-overlap verification so stale details never bleed onto empty slots,
   surfacing concise new summary facts inline and full lines to ``reader_lines`` for
   ``Left Alt + Up/Down`` and full repeat.
3. Counts visible interactive sibling items inside list containers for ``N of M`` position.
"""
from __future__ import annotations

import re
import time
from typing import Any

from elite_access.native_client import NativeReadError
from native.menu_discovery import DiscoveryPacket
from native.menu_watch_probe import PacketAnchorChanged
from native.scaleform._i18n import _pick
from native.scaleform.dom import _collect_structured_texts, _read_ref_or_child_text, _safe_from_display
from native.scaleform.focus_format import _clean_text_token, _looks_like_description_sentence
from native.scaleform.labels import (
    POPUP_LABELS,
    _is_interactive_control_class,
    _is_list_container_class,
    _short_class_name,
)
from native.scaleform.memory import _cached_class_name
from native.scaleform.models import UIReadAborted, UISessionCache

_INTERACTIVE_HEADER_REJECT_CLASSES = frozenset({
    'Button', 'ToggleButton', 'CheckBox', 'RadioButton', 'ComboBox',
    'InputField', 'SearchInputField', 'Slider', 'NumericStepper',
    'RightPanel', 'LeftPanel', 'VDataPane', 'HWrapDataPane', 'ScrollPane',
})
_POPUP_SUFFIXES = ('Popup', 'PopUp', 'Dialog', 'Modal')
_POPUP_TITLE_FIELDS = ('titleField', 'title', 'headerLabel', 'popupHeader', 'header')
_POPUP_SUFFIX_RE = re.compile(r'(?:Popup|PopUp|Dialog|Modal)$')
_CHROME_CLASS_SUFFIXES = (
    'Skin', 'Shape', 'Spacer', 'Rule', 'Asset', 'Image',
    'ScrollBar', 'Spinner', 'Gradient', 'Divider', 'StripedBox',
)
_CHROME_NAMES = frozenset({
    'background', 'backgroundOpaque', 'leftBackground', 'rightBackground',
    'hitBox', 'focusIndicator', 'glow', 'highlight', 'iconColorTransformShim',
    'stripes', 'image', 'shipImage', 'vScrollbar', 'hScrollbar',
})
_COMPANION_PANE_HINTS = ('rightpanel', 'detail', 'info', 'summary', 'preview', 'inspector')
_SPLIT_PANE_LABELS: dict[str, tuple[str, str]] = {
    'leftpanel': ('좌측 패널', 'Left panel'),
    'rightpanel': ('우측 패널', 'Right panel'),
    'centerpanel': ('중앙 패널', 'Center panel'),
    'toppanel': ('상단 패널', 'Top panel'),
    'bottompanel': ('하단 패널', 'Bottom panel'),
    'detailspanel': ('상세 패널', 'Details panel'),
    'infopanel': ('정보 패널', 'Info panel'),
}
_NUMERIC_OR_CREDITS_RE = re.compile(r'^[+\-]?\d[\d,]*(?:\.\d+)?(?:\s*(?:Cr|%|Ly|Ls|T|t))?$', re.IGNORECASE)
_SECTION_CACHE_TTL_S = 1.5


def _safe_children(graph: DiscoveryPacket, node: dict, limit: int = 32) -> list[dict]:
    try:
        return list(graph.menu.children(node)[:limit])
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return []


def _node_short_class(graph: DiscoveryPacket, node: dict, cache: UISessionCache | None) -> str:
    if node.get('kind') != 'container':
        return ''
    obj = _safe_from_display(graph, node)
    if obj is None:
        return ''
    try:
        return _short_class_name(_cached_class_name(graph, obj, cache))
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return ''


def _is_chrome_node(graph: DiscoveryPacket, node: dict, cache: UISessionCache | None) -> bool:
    if node.get('own_visible') is False:
        return True
    kind = node.get('kind')
    if kind not in ('container', 'text'):
        return True
    name = node.get('name') or ''
    if name in _CHROME_NAMES:
        return True
    if kind == 'container':
        short = _node_short_class(graph, node, cache)
        if short and any(short.endswith(sfx) for sfx in _CHROME_CLASS_SUFFIXES):
            return True
    return False


def _visible_content_children(
    graph: DiscoveryPacket, node: dict, cache: UISessionCache | None, *, limit: int = 24,
) -> list[dict]:
    raw = [ch for ch in _safe_children(graph, node, limit=limit) if not _is_chrome_node(graph, ch, cache)]
    # Scaleform Flex containers (HBox/VBox/Canvas/Panel) commonly hold up to two anonymous
    # (cls=='') child Sprites: a skin holder (containing only Skin/chrome) and a content holder.
    out: list[dict] = []
    for ch in raw:
        if ch.get('kind') == 'container':
            cname = ch.get('name') or ''
            if (not cname or cname.startswith('instance')) and not _node_short_class(graph, ch, cache):
                inner = [
                    sub for sub in _safe_children(graph, ch, limit=limit)
                    if not _is_chrome_node(graph, sub, cache)
                ]
                out.extend(inner)
                continue
        out.append(ch)
    return out


def _contains_interactive_descendant(
    graph: DiscoveryPacket, node: dict, cache: UISessionCache | None,
    *, max_depth: int = 3, max_nodes: int = 24,
) -> bool:
    queue: list[tuple[dict, int]] = [(node, 0)]
    seen: set[int] = set()
    while queue and len(seen) < max_nodes:
        cur, depth = queue.pop(0)
        addr = cur['address']
        if addr in seen or cur.get('own_visible') is False:
            continue
        seen.add(addr)
        if cur.get('kind') != 'container':
            continue
        short = _node_short_class(graph, cur, cache)
        if short:
            if (
                short in _INTERACTIVE_HEADER_REJECT_CLASSES
                or _is_list_container_class(short)
                or short.endswith('ItemRenderer')
                or short.endswith('Button')
            ):
                return True
            if any(short.endswith(sfx) for sfx in _CHROME_CLASS_SUFFIXES):
                continue
        if depth < max_depth:
            for ch in _safe_children(graph, cur, limit=16):
                if ch.get('kind') == 'container' and ch.get('own_visible') is not False:
                    queue.append((ch, depth + 1))
    return False


def _extract_heading_from_container(
    graph: DiscoveryPacket, node: dict, cache: UISessionCache | None,
) -> tuple[str | None, str | None, tuple[str, ...]]:
    """Extract (title, subtitle, extra_lines) from a static non-interactive header container."""
    if _contains_interactive_descendant(graph, node, cache):
        return None, None, ()
    rows, desc = _collect_structured_texts(graph, node, max_nodes=36)
    title: str | None = None
    subtitle: str | None = desc
    extras: list[str] = []
    for raw in rows:
        tok = _clean_text_token(raw)
        if not tok:
            continue
        is_paired = ': ' in tok
        is_sentence = _looks_like_description_sentence(tok) or tok.endswith(('.', '!', '?'))
        if (
            title is None
            and not is_paired
            and not is_sentence
            and len(tok) <= 48
            and not _NUMERIC_OR_CREDITS_RE.match(tok)
        ):
            title = tok
        elif subtitle is None and is_sentence:
            subtitle = tok
        elif tok != title and tok != subtitle and tok not in extras:
            extras.append(tok)
    return title, subtitle, tuple(extras)


def _find_prev_content_sibling(
    graph: DiscoveryPacket, parent_node: dict, branch_addr: int, cache: UISessionCache | None,
) -> dict | None:
    content = _visible_content_children(graph, parent_node, cache, limit=24)
    for idx, ch in enumerate(content):
        if ch['address'] == branch_addr:
            return content[idx - 1] if idx > 0 else None
    return None


def _resolve_generic_section_context(
    graph: DiscoveryPacket,
    node: dict,
    ancestors: tuple[tuple[dict, str | None], ...],
    cache: UISessionCache | None,
) -> tuple[str | None, str | None, str | None, tuple[str, ...]]:
    """Derive (section_name, section_label, subtitle, extra_lines) from live Scaleform layout."""
    if not ancestors:
        return None, None, None, ()
    root_addr = ancestors[0][0]['address']
    parent_short_top = _short_class_name(ancestors[-1][1])
    anchor_addr = ancestors[-1][0]['address'] if _is_list_container_class(parent_short_top) else node['address']
    now = time.monotonic()
    sec_cache = getattr(cache, 'generic_sections', None) if cache is not None else None
    cache_key = (root_addr, anchor_addr)
    if isinstance(sec_cache, dict) and cache_key in sec_cache:
        ts, cached_val = sec_cache[cache_key]
        if (now - ts) <= _SECTION_CACHE_TTL_S:
            return cached_val

    result: tuple[str | None, str | None, str | None, tuple[str, ...]] = (None, None, None, ())
    # Walk bottom-up from immediate parent container toward root (skip root itself at index 0).
    for idx in range(len(ancestors) - 1, 0, -1):
        parent_node, parent_cls = ancestors[idx]
        parent_short = _short_class_name(parent_cls)
        branch_addr = ancestors[idx + 1][0]['address'] if idx + 1 < len(ancestors) else node['address']
        if _is_list_container_class(parent_short):
            continue

        # Detect horizontal container directly OR via Scaleform's anonymous inner content Sprite under HBox.
        is_hbox_holder = parent_short == 'HBox'
        hbox_idx = idx
        if not is_hbox_holder and not parent_short and idx >= 2 and _short_class_name(ancestors[idx - 1][1]) == 'HBox':
            is_hbox_holder = True
            hbox_idx = idx - 1

        # Idiom 2: multi-column HBox body row paired with an immediately preceding HBox header row.
        if is_hbox_holder and hbox_idx >= 1:
            body_cols = _visible_content_children(graph, parent_node, cache, limit=12)
            col_idx = next((i for i, c in enumerate(body_cols) if c['address'] == branch_addr), None)
            if col_idx is not None and len(body_cols) >= 2:
                gp_node, gp_cls = ancestors[hbox_idx - 1]
                if _short_class_name(gp_cls) != 'HBox':
                    hbox_addr = ancestors[hbox_idx][0]['address']
                    prev_row = _find_prev_content_sibling(graph, gp_node, hbox_addr, cache)
                    if prev_row is not None and prev_row.get('kind') == 'container':
                        hdr_cols = _visible_content_children(graph, prev_row, cache, limit=12)
                        if len(hdr_cols) == len(body_cols):
                            title, sub, extras = _extract_heading_from_container(graph, hdr_cols[col_idx], cache)
                            if title:
                                result = (f'generic_col:{gp_node["address"]}:{col_idx}', title, sub, extras)
                                break
            continue

        # Idiom 1: vertical container whose immediately preceding visible sibling is a static header.
        prev_sib = _find_prev_content_sibling(graph, parent_node, branch_addr, cache)
        if prev_sib is not None:
            title, sub, extras = _extract_heading_from_container(graph, prev_sib, cache)
            if title:
                result = (f'generic_sec:{parent_node["address"]}:{branch_addr}', title, sub, extras)
                break

    # Idiom 3: semantic split-pane container fallback (e.g. RightPanel / DetailsPanel).
    if result[0] is None:
        for anc_node, anc_cls in reversed(ancestors[1:]):
            for raw_key in (anc_node.get('name') or '', _short_class_name(anc_cls)):
                low = raw_key.lower()
                if low in _SPLIT_PANE_LABELS:
                    ko, en = _SPLIT_PANE_LABELS[low]
                    result = (f'generic_pane:{anc_node["address"]}', _pick(ko, en), None, ())
                    break
            if result[0] is not None:
                break

    if isinstance(sec_cache, dict):
        if len(sec_cache) >= 64:
            sec_cache.pop(next(iter(sec_cache)), None)
        sec_cache[cache_key] = (now, result)
    return result


def _is_companion_pane_candidate(graph: DiscoveryPacket, sib: dict, cache: UISessionCache | None) -> bool:
    if sib.get('kind') != 'container' or sib.get('own_visible') is False:
        return False
    low_name = (sib.get('name') or '').lower()
    low_cls = _node_short_class(graph, sib, cache).lower()
    if any(h in low_name or h in low_cls for h in _COMPANION_PANE_HINTS):
        return True
    return low_cls in ('vdatapane', 'hwrapdatapane', 'scrollpane')


def _companion_matches_focus(item_texts: tuple[str, ...], comp_rows: tuple[str, ...]) -> bool:
    """Verify at least one item text matches a structured companion title/field value (anti-stale guard)."""
    if not item_texts or not comp_rows:
        return False
    field_vals: list[str] = []
    for row in comp_rows[:8]:
        if _looks_like_description_sentence(row):
            continue
        val = row.split(':', 1)[1].strip() if ': ' in row else row.strip()
        norm_v = ' '.join(val.split()).casefold()
        if norm_v:
            field_vals.append(norm_v)
    if not field_vals:
        return False
    for raw in item_texts:
        norm = ' '.join(raw.split()).casefold()
        if len(norm) < 3:
            continue
        for fv in field_vals:
            if norm == fv or (len(norm) >= 5 and len(fv) >= 5 and (norm in fv or fv in norm)):
                return True
    return False


def _token_already_in_texts(candidate: str, existing: tuple[str, ...]) -> bool:
    val = candidate.split(':', 1)[1].strip() if ': ' in candidate else candidate.strip()
    cand_low = candidate.casefold()
    val_low = val.casefold()
    for ex in existing:
        ex_low = ex.casefold()
        if cand_low == ex_low or (val_low and (val_low == ex_low or val_low in ex_low or ex_low in val_low)):
            return True
    return False


def _is_companion_action_bar(graph: DiscoveryPacket, node: dict, cache: UISessionCache | None) -> bool:
    """Reject visible action-button bars (e.g. Hire/Back button VBox) inside a companion detail pane."""
    low_name = (node.get('name') or '').lower()
    if 'button' in low_name or low_name.endswith('btns'):
        return True
    short = _node_short_class(graph, node, cache)
    if _is_list_container_class(short) or short.endswith('Button'):
        return True
    for ch in _visible_content_children(graph, node, cache, limit=8):
        cshort = _node_short_class(graph, ch, cache)
        if _is_list_container_class(cshort) or cshort.endswith('Button'):
            return True
    return False


def _peek_generic_companion_panel(
    graph: DiscoveryPacket,
    ancestors: tuple[tuple[dict, str | None], ...],
    item_texts: tuple[str, ...],
    cache: UISessionCache | None,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Read matching sibling split-pane details -> (prefix_titles, suffix_facts, reader_lines)."""
    if not item_texts or not ancestors:
        return (), (), ()
    in_list = any(_is_list_container_class(_short_class_name(cls)) for _n, cls in ancestors[-4:])
    if not in_list:
        return (), (), ()

    comp_node: dict | None = None
    for idx in range(len(ancestors) - 1, 0, -1):
        anc_node, anc_cls = ancestors[idx]
        anc_short = _short_class_name(anc_cls)
        is_hbox_holder = anc_short == 'HBox' or (
            not anc_short and idx >= 1 and _short_class_name(ancestors[idx - 1][1]) == 'HBox'
        )
        if not is_hbox_holder:
            continue
        branch_addr = ancestors[idx + 1][0]['address'] if idx + 1 < len(ancestors) else -1
        for sib in _visible_content_children(graph, anc_node, cache, limit=12):
            if sib['address'] == branch_addr:
                continue
            if _is_companion_pane_candidate(graph, sib, cache):
                comp_node = sib
                break
        if comp_node is not None:
            break
    if comp_node is None:
        return (), (), ()

    # Unwrap Scaleform's anonymous skin/content wrappers on the companion pane so Skin chrome
    # never consumes the structured-text node/depth budget, and exclude action-button bars.
    raw_comp_children = _visible_content_children(graph, comp_node, cache, limit=12)
    content_targets = [
        tgt for tgt in raw_comp_children
        if not _is_companion_action_bar(graph, tgt, cache)
    ]
    comp_rows_list: list[str] = []
    comp_desc_parts: list[str] = []
    if content_targets:
        for tgt in content_targets[:4]:
            t_rows, t_desc = _collect_structured_texts(graph, tgt, max_nodes=96)
            for r in t_rows:
                if r and r not in comp_rows_list:
                    comp_rows_list.append(r)
            if t_desc and t_desc not in comp_desc_parts:
                comp_desc_parts.append(t_desc)
    elif not raw_comp_children:
        t_rows, t_desc = _collect_structured_texts(graph, comp_node, max_nodes=96)
        comp_rows_list.extend(t_rows)
        if t_desc:
            comp_desc_parts.append(t_desc)
    else:
        return (), (), ()
    comp_rows = tuple(comp_rows_list)
    comp_desc = ' '.join(comp_desc_parts) if comp_desc_parts else None
    if not _companion_matches_focus(item_texts, comp_rows):
        return (), (), ()

    prefix: list[str] = []
    suffix: list[str] = []
    for i, row in enumerate(comp_rows):
        cleaned = _clean_text_token(row)
        if not cleaned or _token_already_in_texts(cleaned, item_texts):
            continue
        if i == 0 and ': ' not in cleaned and len(cleaned) <= 48 and not _looks_like_description_sentence(cleaned):
            prefix.append(cleaned)
        elif len(suffix) < 2 and len(cleaned) <= 48 and not _looks_like_description_sentence(cleaned):
            suffix.append(cleaned)

    rlines: list[str] = []
    for row in comp_rows:
        cleaned = _clean_text_token(row)
        if cleaned and cleaned not in rlines:
            rlines.append(cleaned)
    if comp_desc:
        cleaned_desc = _clean_text_token(comp_desc)
        if cleaned_desc and cleaned_desc not in rlines:
            rlines.append(cleaned_desc)
    return tuple(prefix), tuple(suffix), tuple(rlines)


def _count_generic_list_items(
    graph: DiscoveryPacket,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    focused_index: int | None,
    cache: UISessionCache | None,
) -> int | None:
    if focused_index is None or focused_index < 0 or not ancestors:
        return None
    if not any(_is_list_container_class(_short_class_name(cls)) for _n, cls in ancestors[-3:]):
        return None
    parent_node = ancestors[-1][0]
    kids = _visible_content_children(graph, parent_node, cache, limit=32)
    if not kids:
        return None
    same_cls = 0
    interactive = 0
    for ch in kids:
        cshort = _node_short_class(graph, ch, cache)
        if short_cls and cshort == short_cls:
            same_cls += 1
        elif cshort and _is_interactive_control_class(cshort):
            interactive += 1
    total = same_cls if same_cls > 0 else interactive
    return total if (total >= 1 and focused_index < total) else None


def _humanize_popup_name(raw_name: str) -> str:
    stem = _POPUP_SUFFIX_RE.sub('', raw_name).strip('_ ')
    if not stem or stem.casefold() in ('popup', 'dialog', 'modal'):
        return POPUP_LABELS['popup']
    spaced = re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', stem)
    spaced = re.sub(r'(?<=[A-Z])(?=[A-Z][a-z])', ' ', spaced)
    spaced = spaced.replace('_', ' ').strip()
    return spaced or POPUP_LABELS['popup']


def _resolve_generic_popup_context(
    graph: DiscoveryPacket,
    ancestors: tuple[tuple[dict, str | None], ...],
    cache: UISessionCache | None,
) -> tuple[str | None, str | None, tuple[str, ...]]:
    """Detect unregistered Popup/Dialog/Modal ancestors and extract (title, body, lines)."""
    pop_node: dict | None = None
    pop_token: str | None = None
    for anc_node, anc_cls in reversed(ancestors[1:]):
        short = _short_class_name(anc_cls)
        name = anc_node.get('name') or ''
        if short and short.endswith(_POPUP_SUFFIXES):
            pop_node, pop_token = anc_node, short
            break
        if name and name.endswith(_POPUP_SUFFIXES):
            pop_node, pop_token = anc_node, name
            break
    if pop_node is None or pop_token is None:
        return None, None, ()

    pop_obj = _safe_from_display(graph, pop_node)
    title: str | None = None
    for fld in _POPUP_TITLE_FIELDS:
        cand = _read_ref_or_child_text(graph, pop_obj, pop_node, fld, cache, max_depth=3)
        cleaned = _clean_text_token(cand)
        if cleaned:
            title = cleaned
            break
    if not title:
        title = _humanize_popup_name(pop_token)

    title_key = title.casefold()
    body_lines: list[str] = []
    for ch in _visible_content_children(graph, pop_node, cache, limit=12):
        if _is_companion_action_bar(graph, ch, cache):
            continue
        if ch.get('kind') == 'container' and _contains_interactive_descendant(graph, ch, cache):
            continue
        rows, desc = _collect_structured_texts(graph, ch, max_nodes=48)
        for raw in rows:
            cleaned = _clean_text_token(raw)
            if cleaned and cleaned.casefold() != title_key and cleaned not in body_lines:
                body_lines.append(cleaned)
        if desc:
            cleaned_desc = _clean_text_token(desc)
            if cleaned_desc and cleaned_desc.casefold() != title_key and cleaned_desc not in body_lines:
                body_lines.append(cleaned_desc)
    body = ' '.join(body_lines) if body_lines else None
    return title, body, tuple(body_lines)


def enrich_generic_ui_layout(
    graph: DiscoveryPacket,
    node: dict,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    *,
    section_name: str | None,
    section_label: str | None,
    popup_label: str | None,
    texts: tuple[str, ...],
    description: str | None,
    focused_index: int | None,
    reader_lines: tuple[str, ...],
    cache: UISessionCache | None,
) -> dict[str, Any]:
    """Enrich an unregistered ``generic_ui`` hit with popups, section headings, companion details, and list count."""
    sec_sub: str | None = None
    sec_extras: tuple[str, ...] = ()
    pop_body: str | None = None
    pop_lines: tuple[str, ...] = ()
    if popup_label is None:
        p_lbl, pop_body, pop_lines = _resolve_generic_popup_context(graph, ancestors, cache)
        if p_lbl is not None:
            popup_label = p_lbl
    if section_name is None and popup_label is None:
        s_name, s_lbl, sec_sub, sec_extras = _resolve_generic_section_context(
            graph, node, ancestors, cache,
        )
        if s_name and s_lbl:
            section_name, section_label = s_name, s_lbl

    comp_prefix, comp_suffix, comp_rlines = _peek_generic_companion_panel(
        graph, ancestors, texts, cache,
    )
    if comp_prefix or comp_suffix:
        texts = comp_prefix + texts + comp_suffix

    merged_rlines: list[str] = list(reader_lines)
    for ln in pop_lines:
        if ln and ln not in merged_rlines:
            merged_rlines.append(ln)
    for ln in comp_rlines:
        if ln and ln not in merged_rlines:
            merged_rlines.append(ln)
    if sec_sub and sec_sub not in merged_rlines:
        merged_rlines.append(sec_sub)
    for ex in sec_extras:
        if ex and ex not in merged_rlines:
            merged_rlines.append(ex)
    if not merged_rlines and len(texts) >= 2 and short_cls in ('Box', 'VBox', 'HBox', 'ScrollPane', 'VDataPane'):
        merged_rlines.extend(texts)

    if not description:
        if pop_body:
            description = pop_body
        elif not comp_rlines and sec_sub:
            description = sec_sub

    list_count = _count_generic_list_items(graph, short_cls, ancestors, focused_index, cache)
    return {
        'section_name': section_name,
        'section_label': section_label,
        'popup_label': popup_label,
        'texts': texts,
        'description': description,
        'reader_lines': tuple(merged_rlines),
        'list_count': list_count,
    }
