"""Shared Scaleform display-tree traversal, structured text collection, and ref helpers."""
from __future__ import annotations

import re

from elite_access.native_client import NativeReadError
from native.menu_discovery import DiscoveryPacket
from native.menu_watch_probe import PacketAnchorChanged
from native.scaleform.focus_format import (
    _clean_text_token,
    _looks_like_description_sentence,
    _order_and_clean_texts,
    _sanitize_scaleform_text,
    _text_priority,
)
from native.scaleform.labels import ICON_CLASS_LABELS, _normalize_icon_label, _short_class_name
from native.scaleform import memory as _mem
from native.scaleform.models import UIReadAborted, UISessionCache


def _label_from_slot_metadata(
    graph: DiscoveryPacket,
    obj: dict,
    cache: UISessionCache | None,
) -> str | None:
    """Resolve an icon-only button label from AS3 `_icon`, `_iconFrame`, or `_groupName` slots."""
    for fld in ('_icon', '_iconFrame'):
        lbl = _normalize_icon_label(_mem._read_string_field_fast(graph, obj, fld, cache))
        if lbl:
            return lbl
    group_raw = _mem._read_string_field_fast(graph, obj, '_groupName', cache)
    if group_raw:
        cleaned = re.sub(r'^Outfitting\d*_', '', group_raw.strip().strip('$').rstrip(';')).replace('_', ' ').strip()
        if cleaned:
            return cleaned
    return None


_TABULAR_CONTAINER_CLASSES = frozenset({
    'HWrapBox', 'ScrollPane', 'HWrapDataPane', 'VBox', 'HBox', 'Box',
    'Canvas', 'ViewStack', 'StatusSubPanel', 'SummaryPanel', 'StatsPanel',
    'LoadoutStats', 'StatisticsGrid',
})
_STRUCTURED_SKIP_NAMES = frozenset({
    'backgroundIconAsset', 'background', 'backgroundFrame', 'gradient',
    'hitBox', 'vScrollbar', 'hScrollbar', 'track', 'thumb', 'arrow',
    'iconColorTransformShim', 'footerSpacer', 'footerDivider', 'emptyCanvas',
    'timeField',
})
_GENERIC_COST_LABELS = frozenset({
    'cost', 'price', 'buy price', 'buy', 'credit cost', 'cr', 'credits', 'value',
})
_CREDITS_INT_RE = re.compile(r'([0-9][0-9,]*)')
_MODULE_CLASS_RE = re.compile(r'^(\d+)[A-Za-z]$')
_SLOT_SIZE_RE = re.compile(r'(\d+)')
_VALUE_LIKE_RE = re.compile(
    r'^(?:[+\-]?\d[\d,]*(?:\.\d+)?(?:\s*(?:%|Ly|Ls|kLs|Mm|km|m|T|t|MW|MJ|s|sec|min|h|d|Cr|m/s|/s))?'
    r'|None|N/A|Low|Medium|High|Anarchy|Lawless|Low Security|Medium Security|High Security)$',
    re.IGNORECASE,
)


def _parse_int_amount(text: str | None) -> int | None:
    if not isinstance(text, str):
        return None
    m = _CREDITS_INT_RE.search(text)
    if not m:
        return None
    try:
        return int(m.group(1).replace(',', ''))
    except ValueError:
        return None


def _format_local_row(named_texts: list[tuple[str, str]]) -> tuple[tuple[str, ...], str | None]:
    """Order one leaf row's texts locally and pair label + value as 'Label: Value'."""
    indexed: list[tuple[int, int, str, str]] = []
    for idx, (fname, raw) in enumerate(named_texts):
        norm = _clean_text_token(raw)
        if not norm:
            continue
        indexed.append((_text_priority(fname, norm), idx, fname, norm))
    if not indexed:
        return (), None
    indexed.sort(key=lambda item: (item[0], item[1]))

    primary_entries: list[tuple[int, str]] = []
    desc_parts: list[str] = []
    seen: set[str] = set()
    for prio, _idx, _fname, norm in indexed:
        if norm in seen:
            continue
        seen.add(norm)
        if prio == 3 and (primary_entries or _looks_like_description_sentence(norm)):
            desc_parts.append(norm)
        else:
            primary_entries.append((prio, norm))

    desc = ' '.join(desc_parts) if desc_parts else None
    if not primary_entries:
        return ((desc,), None) if desc else ((), None)

    if len(primary_entries) in (2, 3) and primary_entries[0][0] == 0 and all(p in (1, 2) for p, _ in primary_entries[1:]):
        label = primary_entries[0][1].rstrip(':').strip()
        vals = ', '.join(v for _, v in primary_entries[1:])
        if label and vals:
            return (f'{label}: {vals}',), desc

    return tuple(v for _, v in primary_entries), desc


def _collect_structured_texts(
    graph: DiscoveryPacket,
    node: dict,
    *,
    max_nodes: int = 160,
) -> tuple[tuple[str, ...], str | None]:
    """Depth-first row-preserving text collection for tables, stats panels, and spec panes.

    Prevents global label-before-value sorting across sibling rows (which previously read
    all column headers first followed by all values) while preserving local Label: Value
    pairing inside each row and zipping two-column (labels | values) sibling containers.
    """
    visited: set[int] = set()
    desc_parts: list[str] = []
    desc_seen: set[str] = set()

    def _add_desc(text: str | None) -> None:
        if text and text not in desc_seen:
            desc_seen.add(text)
            desc_parts.append(text)

    def _walk(cur: dict, inherited_name: str, depth: int) -> tuple[list[tuple[str, str]], list[str]]:
        """Return (raw_leaf_pairs, formatted_rows)."""
        addr = cur['address']
        if depth > 14 or len(visited) >= max_nodes or addr in visited:
            return [], []
        if cur.get('own_visible') is False:
            return [], []
        cname = cur.get('name') or ''
        if cname in _STRUCTURED_SKIP_NAMES:
            return [], []
        visited.add(addr)

        eff_name = (
            cname
            if cname and not cname.startswith('instance') and cname not in ('textField', 'labelFieldContainer')
            else inherited_name
        )
        kind = cur.get('kind')
        if kind == 'text':
            try:
                val = graph.menu.text(cur)
                norm = _clean_text_token(val)
                if norm:
                    fname = cname if cname and not cname.startswith('instance') else eff_name
                    return [(fname, norm)], []
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                pass
            return [], []

        if kind != 'container':
            return [], []

        try:
            children = graph.menu.children(cur)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return [], []

        direct_pairs: list[tuple[str, str]] = []
        child_results: list[tuple[list[tuple[str, str]], list[str]]] = []
        for ch in children[:48]:
            if len(visited) >= max_nodes:
                break
            if ch.get('own_visible') is False:
                continue
            ch_name = ch.get('name') or ''
            if ch_name in _STRUCTURED_SKIP_NAMES:
                continue
            if ch.get('kind') == 'text':
                pairs, _ = _walk(ch, eff_name, depth + 1)
                direct_pairs.extend(pairs)
            elif ch.get('kind') == 'container':
                sub_pairs, sub_rows = _walk(ch, eff_name, depth + 1)
                if sub_pairs or sub_rows:
                    child_results.append((sub_pairs, sub_rows))

        # Pure leaf container (e.g. components.status::TableRow, Heading, or wrapped Label).
        if not child_results:
            if not direct_pairs:
                return [], []
            if len(direct_pairs) == 1:
                return direct_pairs, []
            # If a flat container holds repeated alternating (label, value) pairs (e.g. loadoutStats),
            # pair them consecutively instead of sorting across the whole list.
            if len(direct_pairs) >= 4 and len(direct_pairs) % 2 == 0:
                p0 = _text_priority(direct_pairs[0][0], direct_pairs[0][1])
                p1 = _text_priority(direct_pairs[1][0], direct_pairs[1][1])
                if p0 != p1 and all(
                    _text_priority(direct_pairs[i][0], direct_pairs[i][1]) == p0
                    and _text_priority(direct_pairs[i + 1][0], direct_pairs[i + 1][1]) == p1
                    for i in range(0, len(direct_pairs), 2)
                ):
                    rows_out: list[str] = []
                    for i in range(0, len(direct_pairs), 2):
                        r_toks, r_desc = _format_local_row([direct_pairs[i], direct_pairs[i + 1]])
                        rows_out.extend(r_toks)
                        _add_desc(r_desc)
                    return [], rows_out
            r_toks, r_desc = _format_local_row(direct_pairs)
            _add_desc(r_desc)
            return [], list(r_toks)

        # Wrapper around a single child (e.g. Label -> TextAreaSkin -> text): pass up intact.
        if not direct_pairs and len(child_results) == 1:
            return child_results[0]

        # Row container whose children are 2-3 single-text Label wrappers (e.g. StatRow -> [Label, ValueLabel]).
        if (not direct_pairs
                and 2 <= len(child_results) <= 3
                and all(len(sp) == 1 and not sr for sp, sr in child_results)):
            combined = [sp[0] for sp, _sr in child_results]
            prios = [_text_priority(fn, tx) for fn, tx in combined]
            has_label_and_val = (0 in prios and any(p in (1, 2) for p in prios))
            has_text_and_value_like = (
                len(combined) == 2
                and not _VALUE_LIKE_RE.match(combined[0][1])
                and bool(_VALUE_LIKE_RE.match(combined[1][1]))
            )
            if has_label_and_val or has_text_and_value_like:
                if not has_label_and_val and has_text_and_value_like:
                    combined = [('label', combined[0][1]), ('value', combined[1][1])]
                r_toks, r_desc = _format_local_row(combined)
                _add_desc(r_desc)
                return [], list(r_toks)

        # Two-column sibling layout (e.g. leftVBox of N labels, rightVBox of N values).
        if not direct_pairs and len(child_results) == 2:
            left_p, left_r = child_results[0]
            right_p, right_r = child_results[1]
            left_list = list(left_r) + [tx for _, tx in left_p]
            right_list = list(right_r) + [tx for _, tx in right_p]
            if (len(left_list) >= 2
                    and len(left_list) == len(right_list)
                    and all(':' not in s for s in left_list)
                    and all(':' not in s for s in right_list)):
                left_is_labels = sum(1 for s in left_list if not _VALUE_LIKE_RE.match(s)) >= len(left_list) - 1
                right_has_vals = sum(1 for s in right_list if _VALUE_LIKE_RE.match(s)) >= max(1, len(right_list) // 2)
                if left_is_labels and right_has_vals:
                    return [], [f'{l.rstrip(":").strip()}: {r}' for l, r in zip(left_list, right_list)]

        # General multi-row container: emit each child in exact DFS order without cross-row sorting.
        rows_out = []
        if direct_pairs:
            d_toks, d_desc = _format_local_row(direct_pairs)
            rows_out.extend(d_toks)
            _add_desc(d_desc)
        for sub_pairs, sub_rows in child_results:
            if sub_rows:
                rows_out.extend(sub_rows)
            if sub_pairs:
                s_toks, s_desc = _format_local_row(sub_pairs)
                rows_out.extend(s_toks)
                _add_desc(s_desc)
        return [], rows_out

    rem_pairs, rows = _walk(node, '', 0)
    if rem_pairs:
        r_toks, r_desc = _format_local_row(rem_pairs)
        rows.extend(r_toks)
        _add_desc(r_desc)

    deduped: list[str] = []
    seen_rows: set[str] = set()
    for r in rows:
        if r and r not in seen_rows:
            seen_rows.add(r)
            deduped.append(r)

    description = ' '.join(desc_parts) if desc_parts else None
    if not deduped and description:
        return (description,), None
    return tuple(deduped), description


_NAMED_TEXT_SKIP_NAMES = frozenset({
    'backgroundIconAsset', 'timeField', 'remoteShipBG', 'inTransitBG',
    'inTransitHomeScreenBG', 'background', 'backgroundskim', 'backgroundLine',
    'backgroundFrame', 'gradient', 'hitBox', 'vScrollbar', 'hScrollbar',
    'bundleButtonBackground', 'bundleBackground', 'shipImage',
    'shipBlueprint', 'manufacturerIcon',
})


def _collect_named_texts(
    graph: DiscoveryPacket, node: dict, *, max_nodes: int = 48, truncated_out: list[bool] | None = None,
) -> list[tuple[str, str]]:
    out, queue, seen, clipped = [], [node], set(), False
    while queue and len(seen) < max_nodes:
        cur = queue.pop(0)
        addr = cur['address']
        if addr in seen or cur.get('own_visible') is False:
            continue
        if addr != node['address'] and cur.get('name') in _NAMED_TEXT_SKIP_NAMES:
            continue
        seen.add(addr)
        kind = cur.get('kind')
        if kind == 'text':
            try:
                value = graph.menu.text(cur)
                if isinstance(value, str) and value.strip():
                    out.append((cur.get('name') or '', value))
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                pass
        elif kind == 'container':
            try:
                children = graph.menu.children(cur)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                children = ()
            added = 0
            for ch in children[:96]:
                if (ch['address'] not in seen and ch.get('own_visible') is not False
                        and ch.get('kind') in ('text', 'container')
                        and ch.get('name') not in _NAMED_TEXT_SKIP_NAMES):
                    if added >= 32:
                        clipped = True
                        break
                    queue.append(ch)
                    added += 1
    if truncated_out is not None and (clipped or (queue and len(seen) >= max_nodes)):
        truncated_out.append(True)
    return out


def _find_icon_labels(
    graph: DiscoveryPacket,
    node: dict,
    cache: UISessionCache | None,
    *,
    max_nodes: int = 24,
) -> tuple[str | None, str | None]:
    """Single-pass BFS returning (exact_icon_label, generic_icon_label) from embedded *Icon assets."""
    queue = [node]
    seen: set[int] = set()
    generic_candidate: str | None = None
    while queue and len(seen) < max_nodes:
        cur = queue.pop(0)
        addr = cur['address']
        if addr in seen:
            continue
        seen.add(addr)
        if cur.get('own_visible') is False:
            continue
        if addr != node['address'] and cur.get('kind') == 'container':
            try:
                obj = graph.from_display(addr, cur['owner_slot'])
                short = _short_class_name(_mem._cached_class_name(graph, obj, cache))
                if short in ICON_CLASS_LABELS:
                    return ICON_CLASS_LABELS[short], generic_candidate
                if (
                    generic_candidate is None
                    and short.endswith('Icon')
                    and short not in ('ButtonIcon', 'ClassRatingIcon', 'CategoryIconEmpty', 'ManufacturerIcon')
                ):
                    stem = short[:-4]
                    if stem:
                        generic_candidate = re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', stem)
                elif generic_candidate is None and short.startswith('RP_') and len(short) > 3:
                    generic_candidate = short[3:].replace('_', ' ').strip() or None
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                pass
        if cur.get('kind') == 'container':
            try:
                children = graph.menu.children(cur)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                children = ()
            for ch in children[:16]:
                if ch['address'] not in seen:
                    queue.append(ch)
    return None, generic_candidate


def _find_icon_label(
    graph: DiscoveryPacket,
    node: dict,
    cache: UISessionCache | None,
    *,
    max_nodes: int = 24,
    exact_only: bool = False,
) -> str | None:
    """Resolve an icon-only button's label from its embedded *Icon Flash asset class."""
    exact, generic = _find_icon_labels(graph, node, cache, max_nodes=max_nodes)
    if exact is not None:
        return exact
    return None if exact_only else generic


def _find_descendant_visible(graph: DiscoveryPacket, node: dict, target_name: str, *, max_nodes: int = 24) -> bool | None:
    queue = [node]
    seen: set[int] = set()
    while queue and len(seen) < max_nodes:
        cur = queue.pop(0)
        addr = cur['address']
        if addr in seen:
            continue
        seen.add(addr)
        if addr != node['address'] and cur.get('name') == target_name:
            return cur.get('own_visible') is not False
        if cur.get('kind') == 'container':
            try:
                for ch in graph.menu.children(cur)[:16]:
                    if ch['address'] not in seen:
                        queue.append(ch)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                pass
    return None


_PLAIN_NUMBER_RE = re.compile(r'^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$')
_LEADING_ZERO_PCT_RE = re.compile(r'^0+(?=\d)')


def _clean_hud_text(raw: str | None) -> str | None:
    norm = _sanitize_scaleform_text(raw, drop_symbols=False)
    if not norm or not any(ch.isalnum() for ch in norm):
        return None
    return norm


def _clean_percent_text(raw: str | None) -> str | None:
    norm = _clean_hud_text(raw)
    if norm is None:
        return None
    if norm.endswith('%'):
        return _LEADING_ZERO_PCT_RE.sub('', norm)
    return norm


def _collect_subcomponent_texts(graph: DiscoveryPacket, parent: dict, field_name: str,
                                cache: UISessionCache | None = None,
                                *, max_nodes: int = 32) -> tuple[dict | None, list[tuple[str, str]]]:
    """Resolve parent.<field_name> and collect visible named texts only when visible."""
    sub = _mem._read_reference_fast(graph, parent, field_name, cache)
    if sub is None:
        return None, []
    if sub.get('own_visible') is False:
        return sub, []
    disp = sub.get('display')
    if disp not in graph.nodes:
        return sub, []
    node = {**graph.nodes[disp], 'path': []}
    if node.get('own_visible') is False:
        return sub, []
    return sub, _collect_named_texts(graph, node, max_nodes=max_nodes)


def _display_node_for_ref(graph: DiscoveryPacket, ref: dict) -> dict | None:
    disp = ref.get('display')
    if not disp:
        return None
    if disp in graph.nodes:
        node = {**graph.nodes[disp], 'path': []}
    else:
        try:
            node = graph.menu.node(disp, ref['owner_slot'], disp, [])
            graph.nodes[disp] = node
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return None
    if node.get('own_visible') is False:
        return None
    return node


def _read_text_ref_resolved(
    graph: DiscoveryPacket,
    parent: dict,
    field_name: str,
    cache: UISessionCache | None = None,
) -> tuple[bool, str | None]:
    """Read a direct TextField child reference, returning (resolved, text)."""
    ref = None
    for is_text in (True, False):
        ref = _mem._read_reference_fast(graph, parent, field_name, cache, text=is_text)
        if ref is not None:
            break
    if ref is None:
        return False, None
    if ref.get('own_visible') is False:
        return True, None
    if isinstance(ref.get('text'), str) and ref['text'].strip():
        return True, _clean_hud_text(ref['text'])
    node = _display_node_for_ref(graph, ref)
    if node is None:
        disp = ref.get('display')
        nodes = getattr(graph, 'nodes', None)
        if disp and isinstance(nodes, dict) and disp in nodes and nodes[disp].get('own_visible') is False:
            return True, None
        return False, None
    if node.get('kind') == 'text':
        try:
            return True, _clean_hud_text(graph.menu.text(node))
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return True, None
    txts = _collect_named_texts(graph, node, max_nodes=8)
    for _n, val in txts:
        cleaned = _clean_hud_text(val)
        if cleaned:
            return True, cleaned
    return True, None


def _read_text_ref(graph: DiscoveryPacket, parent: dict, field_name: str,
                   cache: UISessionCache | None = None) -> str | None:
    """Read a direct TextField child reference (e.g. speed.speedText) using bulk-cached offsets."""
    _resolved, text = _read_text_ref_resolved(graph, parent, field_name, cache)
    return text


def _read_multiline_text_ref(
    graph: DiscoveryPacket,
    parent: dict,
    field_name: str,
    cache: UISessionCache | None = None,
) -> tuple[str, ...]:
    """Read all non-empty cleaned lines from a multi-line TextField (e.g. targetPanel.info)."""
    ref = None
    for is_text in (True, False):
        ref = _mem._read_reference_fast(graph, parent, field_name, cache, text=is_text)
        if ref is not None:
            break
    if ref is None or ref.get('own_visible') is False:
        return ()
    raw = ref.get('text') if isinstance(ref.get('text'), str) else None
    if not raw:
        node = _display_node_for_ref(graph, ref)
        if node is None:
            return ()
        if node.get('kind') == 'text':
            try:
                raw = graph.menu.text(node)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                raw = None
        else:
            txts = _collect_named_texts(graph, node, max_nodes=12)
            lines: list[str] = []
            for _n, val in txts:
                if not isinstance(val, str) or '\0' in val:
                    continue
                for ln in val.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
                    cleaned = _clean_hud_text(ln)
                    if cleaned and cleaned not in lines:
                        lines.append(cleaned)
            return tuple(lines)
    if not isinstance(raw, str) or '\0' in raw:
        return ()
    lines = []
    for ln in raw.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        cleaned = _clean_hud_text(ln)
        if cleaned and cleaned not in lines:
            lines.append(cleaned)
    return tuple(lines)


def _read_first_line_text_ref(graph: DiscoveryPacket, parent: dict, field_name: str,
                              cache: UISessionCache | None = None) -> str | None:
    """Read first non-empty line from a multi-line TextField (e.g. targetPanel.info)."""
    lines = _read_multiline_text_ref(graph, parent, field_name, cache)
    return lines[0] if lines else None


def _pick_first_text(named_texts: list[tuple[str, str]], *names: str) -> str | None:
    wanted = {n.lower() for n in names}
    for fname, val in named_texts:
        if (fname or '').lower() in wanted:
            cleaned = _clean_hud_text(val)
            if cleaned:
                return cleaned
    return None


def _find_ancestor(
    ancestors: tuple[tuple[dict, str | None], ...],
    *,
    classes: tuple[str, ...] = (),
    names: tuple[str, ...] = (),
) -> tuple[dict, str | None] | None:
    for anc_node, anc_cls in reversed(ancestors):
        if classes and _short_class_name(anc_cls) in classes:
            return anc_node, anc_cls
        if names and (anc_node.get('name') or '') in names:
            return anc_node, anc_cls
    return None


def _safe_from_display(graph: DiscoveryPacket, node: dict | None) -> dict | None:
    if node is None:
        return None
    try:
        return graph.from_display(node['address'], node['owner_slot'])
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None


def _find_visible_child(
    graph: DiscoveryPacket,
    parent_node: dict,
    target_names: tuple[str, ...],
    *,
    max_depth: int = 3,
    max_nodes: int = 48,
    case_insensitive: bool = False,
    skip_names: frozenset[str] = frozenset(),
) -> dict | None:
    wanted = {n.lower() for n in target_names} if case_insensitive else set(target_names)
    queue: list[tuple[dict, int]] = [(parent_node, 0)]
    seen: set[int] = set()
    while queue and len(seen) < max_nodes:
        cur, depth = queue.pop(0)
        addr = cur['address']
        if addr in seen or cur.get('own_visible') is False:
            continue
        seen.add(addr)
        cname = cur.get('name') or ''
        if addr != parent_node['address']:
            key = cname.lower() if case_insensitive else cname
            if key in wanted:
                return cur
            if cname in skip_names:
                continue
        if depth < max_depth and cur.get('kind') == 'container':
            try:
                for ch in graph.menu.children(cur)[:24]:
                    if ch['address'] not in seen:
                        queue.append((ch, depth + 1))
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                pass
    return None


def _read_node_first_text(graph: DiscoveryPacket, node: dict | None, *, max_nodes: int = 16) -> str | None:
    if node is None or node.get('own_visible') is False:
        return None
    if node.get('kind') == 'text':
        try:
            return _clean_text_token(graph.menu.text(node))
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return None
    texts, _ = _order_and_clean_texts(_collect_named_texts(graph, node, max_nodes=max_nodes))
    return texts[0] if texts else None


def _read_ref_or_child_node(
    graph: DiscoveryPacket,
    owner_obj: dict | None,
    owner_node: dict | None,
    field_name: str,
    cache: UISessionCache | None,
    *,
    max_depth: int = 3,
    case_insensitive: bool = False,
) -> tuple[dict | None, dict | None]:
    if owner_obj is not None:
        ref = _mem._read_reference_fast(graph, owner_obj, field_name, cache)
        if ref is not None:
            if ref.get('own_visible') is False:
                return None, None
            disp = ref.get('display')
            if disp in graph.nodes:
                dnode = _mem._display_node_with_name(graph, disp, path=[])
                if dnode.get('own_visible') is False:
                    return None, None
                return ref, dnode
            return ref, None
    if owner_node is not None:
        child = _find_visible_child(
            graph, owner_node, (field_name,),
            max_depth=max_depth, case_insensitive=case_insensitive,
        )
        if child is not None:
            return _safe_from_display(graph, child), child
    return None, None


def _read_ref_or_child_text(
    graph: DiscoveryPacket,
    owner_obj: dict | None,
    owner_node: dict | None,
    field_name: str,
    cache: UISessionCache | None,
    *,
    max_depth: int = 3,
    case_insensitive: bool = False,
) -> str | None:
    if owner_obj is not None:
        resolved, val = _read_text_ref_resolved(graph, owner_obj, field_name, cache)
        if resolved:
            return val or None
    if owner_node is not None:
        child = _find_visible_child(
            graph, owner_node, (field_name,),
            max_depth=max_depth, case_insensitive=case_insensitive,
        )
        if child is not None:
            return _read_node_first_text(graph, child, max_nodes=12)
    return None


def _read_ref_or_child_all_texts(
    graph: DiscoveryPacket,
    owner_obj: dict | None,
    owner_node: dict | None,
    field_name: str,
    cache: UISessionCache | None,
    *,
    max_depth: int = 3,
    max_nodes: int = 32,
    structured: bool = False,
) -> tuple[tuple[str, ...], str | None]:
    ref_obj, dnode = _read_ref_or_child_node(
        graph, owner_obj, owner_node, field_name, cache, max_depth=max_depth,
    )
    if dnode is not None:
        if structured:
            return _collect_structured_texts(graph, dnode, max_nodes=max_nodes)
        return _order_and_clean_texts(_collect_named_texts(graph, dnode, max_nodes=max_nodes))
    if ref_obj is not None and isinstance(ref_obj.get('text'), str):
        tok = _clean_text_token(ref_obj['text'])
        if tok:
            return (tok,), None
    return (), None


def _read_tooltip_item_texts(
    graph: DiscoveryPacket,
    tip_obj: dict | None,
    tip_node: dict | None,
    cache: UISessionCache | None,
) -> tuple[str, ...]:
    """Read ButtonToolTip / ButtonToolTipItem (titleContainer, subtitleContainer, _title, _subtitle)."""
    if tip_obj is not None and tip_obj.get('own_visible') is False:
        return ()
    if tip_node is not None and tip_node.get('own_visible') is False:
        return ()
    parts: list[str] = []
    for fld in ('titleContainer', 'subtitleContainer'):
        txt = _read_ref_or_child_text(graph, tip_obj, tip_node, fld, cache, max_depth=2)
        if txt and txt not in parts:
            parts.append(txt)
    if not parts and tip_obj is not None:
        for sfld in ('_title', '_subtitle'):
            sval = _clean_text_token(_mem._read_string_field_fast(graph, tip_obj, sfld, cache))
            if sval and sval not in parts:
                parts.append(sval)
    if not parts and tip_node is not None:
        raw_texts, _ = _order_and_clean_texts(_collect_named_texts(graph, tip_node, max_nodes=16))
        for rt in raw_texts:
            if rt not in parts:
                parts.append(rt)
    return tuple(parts)


def _merge_desc(existing: str | None, extra_parts: list[str], *, sep: str = ', ') -> str | None:
    chunks: list[str] = []
    seen: set[str] = set()
    for part in extra_parts:
        cleaned = _clean_text_token(part) if isinstance(part, str) else None
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            chunks.append(cleaned)
    if existing:
        ex = existing.strip()
        if ex and ex.lower() not in seen:
            chunks.append(ex)
    return sep.join(chunks) if chunks else existing
