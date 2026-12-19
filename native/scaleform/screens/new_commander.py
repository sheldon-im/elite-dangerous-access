"""New Commander wizard (NewCommanderScreen2App) step, package card, location, and summary readers.

The wizard keeps its readable text on each item renderer's skin (``PackageItemSkin``,
``LocationItemSkin``) and on the step screens' own AS3 references, several layers below the
focused control. Reading those named references directly avoids the generic text walk's node
budget, which these controls overrun (live capture: first package text at BFS node 63 of 103,
first location text at node 49 of 52, budget 48).
"""
from __future__ import annotations

from elite_access.native_client import NativeReadError
from native.menu_discovery import DiscoveryPacket
from native.menu_watch_probe import PacketAnchorChanged
from native.scaleform._i18n import _position_text, _t
from native.scaleform.dom import (
    _display_node_for_ref,
    _find_ancestor,
    _read_ref_or_child_node,
    _read_ref_or_child_text,
    _safe_from_display,
)
from native.scaleform.focus_format import _clean_text_token
from native.scaleform.memory import _read_reference_fast
from native.scaleform.models import UIReadAborted, UISessionCache
from native.scaleform.screens._batch import (
    _read_refs_or_child_nodes_batch,
    _read_refs_or_child_texts_batch,
)


_NEW_COMMANDER_WIZARD_ROOTS = frozenset({'NewCommanderScreen2App'})
_STEP_SCREEN_NAMES = frozenset({
    'enterNameScreen', 'selectPackageScreen', 'packageDetailsScreen',
    'nameShipScreen', 'selectLocationScreen', 'summaryScreen',
})
_LOCATION_BUTTON_NAMES = frozenset({'trainingZoneButton', 'packageLocationButton'})
_STICKER_NAMES = ('loadoutSticker', 'locationSticker', 'balanceSticker')
_VALUE_FIELD_NAMES = frozenset({'valueLabel', 'contents', 'detailField'})
_BUTTON_NAMES = frozenset({'confirmButton', 'backButton', 'continueButton', 'exitToMainMenuButton', 'buyBundleBtn'})
# Node bounds for the small, known panels read below. Measured visible nodes on the live
# capture: package info rows ~30, details stats ~170, licence card ~120, whole card ~100.
_ROWS_MAX_NODES = 64
_PANEL_MAX_NODES = 256


def _resolve_ref_node(graph: DiscoveryPacket, ref: dict | None, node: dict | None) -> dict | None:
    """Return the display node for a resolved AS3 reference, loading it when the packet has not seen it."""
    if node is not None or ref is None:
        return node
    return _display_node_for_ref(graph, ref)


def _skin_of(graph: DiscoveryPacket, obj: dict | None, cache: UISessionCache | None) -> tuple[dict | None, dict | None]:
    """Resolve a component's ``_skin`` reference to (skin object, skin display node)."""
    if obj is None:
        return None, None
    ref = _read_reference_fast(graph, obj, '_skin', cache)
    if ref is None or ref.get('own_visible') is False:
        return None, None
    return ref, _display_node_for_ref(graph, ref)


def _node_ref(
    graph: DiscoveryPacket,
    owner_obj: dict | None,
    owner_node: dict | None,
    field: str,
    cache: UISessionCache | None,
    *,
    max_depth: int = 4,
) -> dict | None:
    ref, node = _read_ref_or_child_node(graph, owner_obj, owner_node, field, cache, max_depth=max_depth)
    return _resolve_ref_node(graph, ref, node)


def _visible_children(graph: DiscoveryPacket, node: dict | None, limit: int = 32) -> list[dict]:
    if node is None:
        return []
    try:
        return [c for c in graph.menu.children(node)[:limit] if c.get('own_visible') is not False]
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return []


def _pair(label: str | None, value: str | None) -> str | None:
    if label and value:
        return f'{label}: {value}'
    return value or None


def _collect_labelled_texts(
    graph: DiscoveryPacket,
    root: dict,
    *,
    max_nodes: int,
    exclude_addrs: frozenset[int] | set[int] = frozenset(),
    exclude_names: frozenset[str] = frozenset(),
) -> list[str]:
    """Collect visible texts under a known wizard panel in display order, pairing 'label: value'.

    Depth-first with no depth cap (the stats and licence texts sit 15-17 levels down), bounded
    by max_nodes. A text owned by a field named 'label' is joined with the following text when
    that one is owned by a value field (valueLabel / contents / detailField).
    """
    tokens: list[tuple[str, str]] = []
    visited: set[int] = set()
    stack: list[tuple[dict, str]] = [(root, '')]
    while stack and len(visited) < max_nodes:
        cur, owner = stack.pop()
        addr = cur['address']
        if addr in visited or addr in exclude_addrs or cur.get('own_visible') is False:
            continue
        name = cur.get('name') or ''
        if name in exclude_names:
            continue
        visited.add(addr)
        if name and not name.startswith('instance'):
            owner = name
        if cur.get('kind') == 'text':
            try:
                raw = graph.menu.text(cur)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                raw = None
            tok = _clean_text_token(raw)
            if tok:
                tokens.append((owner, tok))
        elif cur.get('kind') == 'container':
            for ch in reversed(_visible_children(graph, cur)):
                stack.append((ch, owner))
    out: list[str] = []
    i = 0
    while i < len(tokens):
        owner, tok = tokens[i]
        if owner == 'label' and i + 1 < len(tokens) and tokens[i + 1][0] in _VALUE_FIELD_NAMES:
            tok = _pair(tok, tokens[i + 1][1]) or tok
            i += 1
        if tok not in out:
            out.append(tok)
        i += 1
    return out


def _read_step_label(
    graph: DiscoveryPacket,
    ancestors: tuple[tuple[dict, str | None], ...],
    cache: UISessionCache | None,
) -> str | None:
    """Read 'Step N of M' from the wizard's Stepper (numberLabel text plus its progress dots)."""
    content = _find_ancestor(ancestors, classes=('Content',))
    if content is None:
        return None
    c_node = content[0]
    c_obj = _safe_from_display(graph, c_node)
    st_ref, st_node = _read_ref_or_child_node(graph, c_obj, c_node, 'stepper', cache, max_depth=4)
    st_node = _resolve_ref_node(graph, st_ref, st_node)
    if st_node is None:
        return None
    num_txt = _read_ref_or_child_text(graph, st_ref, st_node, 'numberLabel', cache, max_depth=5)
    if not num_txt or not num_txt.strip().isdigit():
        return None
    step = int(num_txt.strip())
    total = 0
    dots = _node_ref(graph, st_ref, st_node, 'dots', cache, max_depth=5)
    # Stepper.dots is a Canvas: one child holds the skin, the other holds one dot per step.
    for holder in _visible_children(graph, dots, limit=4):
        total = max(total, len(_visible_children(graph, holder, limit=16)))
    if total >= step >= 1:
        return _t('{1}단계 중 {0}단계', 'Step {0} of {1}', step, total)
    if step >= 1:
        return _t('{0}단계', 'Step {0}', step)
    return None


def _read_package_card(
    graph: DiscoveryPacket,
    node: dict,
    obj: dict | None,
    ancestors: tuple[tuple[dict, str | None], ...],
    focused_index: int | None,
    cache: UISessionCache | None,
) -> tuple[str, ...]:
    """Read a focused PackageItem card: title, ship, info rows, loadout, and position."""
    skin_obj, skin_node = _skin_of(graph, obj, cache)
    texts: list[str] = []
    if skin_obj is not None:
        vals = _read_refs_or_child_texts_batch(
            graph, skin_obj, skin_node,
            ('packageType', 'packageTitle', 'shipModel', 'loadOutLabel', 'loadOutField'),
            cache, max_depth=8,
        )
        for fld in ('packageTitle', 'packageType', 'shipModel'):
            val = vals.get(fld)
            if val and val not in texts:
                texts.append(val)
        items_node = _node_ref(graph, skin_obj, skin_node, 'items', cache, max_depth=8)
        if items_node is not None:
            rows = _collect_labelled_texts(graph, items_node, max_nodes=_ROWS_MAX_NODES)
            texts.extend(r for r in rows if r not in texts)
        loadout = _pair(vals.get('loadOutLabel'), vals.get('loadOutField'))
        if loadout and loadout not in texts:
            texts.append(loadout)
    if not texts:
        texts = _collect_labelled_texts(graph, node, max_nodes=_PANEL_MAX_NODES)
    if texts and ancestors and type(focused_index) is int and focused_index >= 0:
        total = sum(1 for c in _visible_children(graph, ancestors[-1][0]) if c.get('kind') == 'container')
        if total > focused_index:
            texts.append(_position_text(focused_index + 1, total))
    return tuple(texts)


def _read_location_button(
    graph: DiscoveryPacket,
    obj: dict | None,
    cache: UISessionCache | None,
) -> tuple[tuple[str, ...], str | None]:
    """Read a starting-location button's system name, warning, and description from its skin."""
    skin_obj, skin_node = _skin_of(graph, obj, cache)
    if skin_obj is None:
        return (), None
    vals = _read_refs_or_child_texts_batch(
        graph, skin_obj, skin_node, ('title', 'warningField', 'systemDescription'), cache, max_depth=8,
    )
    texts = tuple(v for v in (vals.get('title'), vals.get('warningField')) if v)
    return texts, vals.get('systemDescription')


def _read_package_details_summary(
    graph: DiscoveryPacket,
    screen_node: dict,
    cache: UISessionCache | None,
) -> list[str]:
    """Collect the package details step: title, ship, stats, loadout/location/balance, description."""
    s_obj = _safe_from_display(graph, screen_node)
    refs = _read_refs_or_child_nodes_batch(graph, s_obj, screen_node, ('panel',) + _STICKER_NAMES, cache, max_depth=8)
    parts: list[str] = []
    p_obj, p_node = refs.get('panel', (None, None))
    p_node = _resolve_ref_node(graph, p_obj, p_node)
    desc_txt: str | None = None
    if p_obj is not None or p_node is not None:
        vals = _read_refs_or_child_texts_batch(
            graph, p_obj, p_node, ('packageTitle', 'shipModel', 'descriptionField'), cache, max_depth=8,
        )
        for fld in ('packageTitle', 'shipModel'):
            val = vals.get(fld)
            if val and val not in parts:
                parts.append(val)
        desc_txt = vals.get('descriptionField')
        sec_node = _node_ref(graph, p_obj, p_node, 'sections', cache, max_depth=8)
        if sec_node is not None:
            stats = _collect_labelled_texts(graph, sec_node, max_nodes=_PANEL_MAX_NODES)
            parts.extend(s for s in stats if s not in parts)
    for sticker in _STICKER_NAMES:
        st_obj, st_node = refs.get(sticker, (None, None))
        st_node = _resolve_ref_node(graph, st_obj, st_node)
        if st_obj is None and st_node is None:
            continue
        vals = _read_refs_or_child_texts_batch(graph, st_obj, st_node, ('label', 'detailField'), cache, max_depth=4)
        line = _pair(vals.get('label'), vals.get('detailField'))
        if line and line not in parts:
            parts.append(line)
    if desc_txt and desc_txt not in parts:
        parts.append(desc_txt)
    return parts


def _read_summary_step(
    graph: DiscoveryPacket,
    screen_node: dict,
    focused_addr: int,
    cache: UISessionCache | None,
) -> list[str]:
    """Collect the final summary step: the pilot's licence card and the 'You are ready' confirmation."""
    s_obj = _safe_from_display(graph, screen_node)
    refs = _read_refs_or_child_nodes_batch(
        graph, s_obj, screen_node, ('license', 'summaryConfirmation', 'creationError'), cache, max_depth=8,
    )
    parts: list[str] = []
    for fld in ('creationError', 'license', 'summaryConfirmation'):
        r_obj, r_node = refs.get(fld, (None, None))
        r_node = _resolve_ref_node(graph, r_obj, r_node)
        if r_node is None:
            continue
        texts = _collect_labelled_texts(
            graph, r_node, max_nodes=_PANEL_MAX_NODES,
            exclude_addrs={focused_addr}, exclude_names=_BUTTON_NAMES,
        )
        parts.extend(t for t in texts if t not in parts)
    return parts


def _peek_new_commander_wizard_context(
    graph: DiscoveryPacket,
    node: dict,
    obj: dict | None,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    section_name: str | None,
    section_label: str | None,
    popup_label: str | None,
    texts: tuple[str, ...],
    description: str | None,
    focused_index: int | None,
    cache: UISessionCache | None,
) -> tuple[str | None, str | None, tuple[str, ...], str | None, int | None]:
    """Add step position, package card, location, and step summary text to New Commander wizard focus."""
    if popup_label is not None or _find_ancestor(
        ancestors, classes=('ConfirmPurchasePopup',), names=('confirmPurchasePopup',),
    ) is not None:
        return section_name, section_label, texts, description, focused_index

    step_screen = None
    for anc_node, _anc_cls in reversed(ancestors):
        if (anc_node.get('name') or '') in _STEP_SCREEN_NAMES:
            step_screen = anc_node
            break

    if section_name is None and step_screen is not None:
        step_label = _read_step_label(graph, ancestors, cache)
        if step_label:
            section_name = step_screen.get('name')
            section_label = step_label

    if short_cls == 'PackageItem':
        card = _read_package_card(graph, node, obj, ancestors, focused_index, cache)
        if card:
            # Position is already part of the card text ("1 of 2"); drop the generic "item N".
            return section_name, section_label, card, description, None
    elif (node.get('name') or '') in _LOCATION_BUTTON_NAMES:
        loc_texts, loc_desc = _read_location_button(graph, obj, cache)
        if loc_texts:
            return section_name, section_label, loc_texts, loc_desc or description, focused_index

    if step_screen is not None and not description:
        step_name = step_screen.get('name')
        parts: list[str] = []
        if step_name == 'packageDetailsScreen':
            parts = _read_package_details_summary(graph, step_screen, cache)
        elif step_name == 'summaryScreen':
            parts = _read_summary_step(graph, step_screen, node['address'], cache)
        parts = [p for p in parts if p not in texts]
        if parts:
            description = ', '.join(parts)
    return section_name, section_label, texts, description, focused_index
