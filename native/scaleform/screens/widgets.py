"""Shared Scaleform screen widget helpers (list items, tabs, steppers, sliders, label containers)."""
from __future__ import annotations

import math
import re

from elite_access.native_client import NativeReadError
from native.menu_discovery import DiscoveryPacket
from native.menu_watch_probe import PacketAnchorChanged
from native.scaleform._i18n import _ordinal_text
from native.scaleform.hud._fast_root import _batch_fields
from native.scaleform.dom import (
    _collect_named_texts,
    _find_ancestor,
    _find_visible_child,
    _read_node_first_text,
    _read_ref_or_child_node,
    _read_ref_or_child_text,
    _read_text_ref,
    _safe_from_display,
)
from native.scaleform.focus_format import _clean_text_token, _order_and_clean_texts
from native.scaleform.labels import (
    _CONTAINER_CLASS_HINTS,
    _NON_INTERACTIVE_CHROME_HINTS,
    _short_class_name,
)
from native.scaleform.memory import (
    _display_node_with_name,
    _read_field_fast,
    _read_number_field,
    _read_reference_fast,
    _read_string_field_fast,
    _safe_short_class_name,
)
from native.scaleform.models import UIReadAborted, UISessionCache


_LIST_ITEM_CLASS_HINTS = ('Button', 'Btn', 'Row', 'ItemRenderer', 'ShopItem', 'ItemSlot', 'Selector')


_INTERACTIVE_CLASS_HINTS = (
    'Button', 'Btn', 'Toggle', 'Check', 'Slider', 'Stepper', 'Combo', 'Drop',
    'Input', 'TextEntry', 'TextInput', 'ItemRenderer', 'Renderer', 'Row', 'Tab', 'Selectable',
)
_NUMERIC_PROGRESS_RE = re.compile(r'^\d+(?:\.\d+)?%?$')


def _is_prunable_leaf(cls: str | None) -> bool:
    if not cls:
        return False
    short = _short_class_name(cls)
    return not any(hint in short for hint in _CONTAINER_CLASS_HINTS)


def _is_non_interactive_chrome(cls: str | None) -> bool:
    if not cls:
        return False
    short = _short_class_name(cls)
    if 'PanelTab' in short:
        return True
    if short.endswith('EntrySkin'):
        return False
    if 'List' in short or 'GridMenu' in short or any(hint in short for hint in _INTERACTIVE_CLASS_HINTS):
        return False
    return any(hint in short for hint in _NON_INTERACTIVE_CHROME_HINTS)


_OUTER_LAYOUT_WRAPPER_NAMES = frozenset({
    'Content', 'VBox', 'HBox', 'Canvas', 'StationContactPopup', 'BasicPanel',
})


def _is_outer_layout_wrapper(cls: str | None) -> bool:
    return bool(cls) and _short_class_name(cls) in _OUTER_LAYOUT_WRAPPER_NAMES


def _is_list_item_class(cls: str | None) -> bool:
    if not cls:
        return False
    short = _short_class_name(cls)
    if 'List' in short or 'Menu' in short or 'Skin' in short:
        return False
    return any(hint in short for hint in _LIST_ITEM_CLASS_HINTS)


def _peek_subpanel_empty_notice(graph: DiscoveryPacket, ancestors: tuple[tuple[dict, str | None], ...]) -> str | None:
    """If focused inside subpanelSelection, check sibling viewStack for an empty/not-installed notice."""
    for idx in range(len(ancestors) - 1, 0, -1):
        anc_node, _anc_cls = ancestors[idx]
        if anc_node.get('name') != 'subpanelSelection':
            continue
        parent_node, _ = ancestors[idx - 1]
        if parent_node.get('kind') != 'container':
            return None
        try:
            sibs = graph.menu.children(parent_node)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return None
        for sib in sibs[:12]:
            if sib.get('name') == 'viewStack' and sib.get('own_visible') is not False:
                for fname, text in _collect_named_texts(graph, sib, max_nodes=24):
                    low = (fname or '').lower()
                    norm = ' '.join(text.split())
                    if not norm:
                        continue
                    if any(k in low for k in ('notinstalled', 'empty', 'noitem', 'nodata', 'nomaterial', 'nocargo')):
                        return norm
                return None
    return None


def _read_label_container_text(
    graph: DiscoveryPacket,
    owner_obj: dict,
    field_name: str,
    cache: UISessionCache | None,
) -> str | None:
    """Read visible text from a core.components::Label AS3 reference."""
    ref = _read_reference_fast(graph, owner_obj, field_name, cache)
    if ref is None or ref.get('own_visible') is False:
        return None
    daddr = ref.get('display')
    if daddr is None or daddr not in graph.nodes:
        return None
    dnode = _display_node_with_name(graph, daddr, path=[])
    if dnode.get('own_visible') is False:
        return None
    for _fname, raw in _collect_named_texts(graph, dnode, max_nodes=12):
        norm = ' '.join(raw.replace('\r\n', '\n').replace('\r', '\n').split())
        if norm and not norm.startswith('$'):
            return norm
    return None


_LOCATION_BTN_TO_LABEL: dict[str, str] = {
    'filtersbtn': 'filtersLabel',
    'galaxyMapbtn': 'galaxymapLabel',
    'systemMapbtn': 'systemmapLabel',
    'planetMapbtn': 'planetmapLabel',
}


def _peek_location_panel_button_label(
    graph: DiscoveryPacket,
    ancestors: tuple[tuple[dict, str | None], ...],
    node_name: str | None,
    cache: UISessionCache | None,
) -> str | None:
    """Peek LocationPanelNew sibling labels (filtersLabel/galaxymapLabel/systemmapLabel/planetmapLabel)."""
    if not node_name or node_name not in _LOCATION_BTN_TO_LABEL:
        return None
    label_field = _LOCATION_BTN_TO_LABEL[node_name]
    loc = _find_ancestor(ancestors, classes=('LocationPanelNew',), names=('locationPanel', 'navContainer'))
    if loc is None and ancestors:
        loc = ancestors[-1]
    if loc is None:
        return None
    loc_node, _ = loc
    loc_obj = _safe_from_display(graph, loc_node)
    return _read_ref_or_child_text(
        graph, loc_obj, loc_node, label_field, cache, max_depth=3, case_insensitive=True,
    )


def _peek_subpanel_active_title(
    graph: DiscoveryPacket,
    ancestors: tuple[tuple[dict, str | None], ...],
    cache: UISessionCache | None,
) -> str | None:
    """Peek active viewStack child's titleField/title for SubPanelContainer (ShipPanel / StatusPanel)."""
    sub_idx: int | None = None
    for idx in range(len(ancestors) - 1, 0, -1):
        if ancestors[idx][0].get('name') == 'subpanelSelection':
            sub_idx = idx
            break
    if sub_idx is None:
        return None
    # Locate the enclosing SubPanelContainer / ShipPanel / StatusPanel or parent holding viewStack.
    vs_node: dict | None = None
    for p_idx in range(sub_idx - 1, max(-1, sub_idx - 4), -1):
        p_node, p_cls = ancestors[p_idx]
        p_obj = _safe_from_display(graph, p_node)
        _, cand = _read_ref_or_child_node(graph, p_obj, p_node, 'viewStack', cache, max_depth=2)
        if cand is not None:
            vs_node = cand
            break
        if _short_class_name(p_cls) in ('SubPanelContainer', 'ShipPanel', 'StatusPanel'):
            break
    if vs_node is None or vs_node.get('kind') != 'container':
        return None
    try:
        vs_children = graph.menu.children(vs_node)
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None
    for ch in vs_children[:12]:
        if ch.get('own_visible') is False or ch.get('kind') != 'container':
            continue
        ch_obj = _safe_from_display(graph, ch)
        for tfld in ('titleField', 'title'):
            title = _read_ref_or_child_text(graph, ch_obj, ch, tfld, cache, max_depth=2)
            if title:
                return title
    return None


def _peek_active_panel_tab_title(
    graph: DiscoveryPacket,
    node: dict,
    obj: dict | None,
    ancestors: tuple[tuple[dict, str | None], ...],
    cache: UISessionCache | None,
    *,
    root_class: str | None,
) -> str | None:
    """Prefer a cockpit panel's live active PanelTab label TextField over hardcoded SECTION_LABELS."""
    if root_class not in ('CockpitExternalPanelApp', 'CockpitInternalPanelApp', 'ChatWindowApp'):
        return None
    # 1. Direct _panelTab reference on HUDPanel (O(1) via cached traits).
    if obj is not None:
        tab_ref = _read_reference_fast(graph, obj, '_panelTab', cache)
        if tab_ref is not None and tab_ref.get('own_visible') is not False:
            tab_lbl = _read_text_ref(graph, tab_ref, 'label', cache)
            if tab_lbl:
                return tab_lbl
            disp = tab_ref.get('display')
            if disp in graph.nodes:
                tnode = _display_node_with_name(graph, disp, path=[])
                lbl_child = _find_visible_child(graph, tnode, ('label',), max_depth=2, max_nodes=12)
                tok = _read_node_first_text(graph, lbl_child, max_nodes=6)
                if tok:
                    return tok

    # 2. Scan sibling PanelTab headers or tabNavigator._tabBar for the highlighted/selected tab.
    for anc_node, anc_cls in reversed(ancestors[-3:]):
        if anc_node.get('kind') != 'container':
            continue
        containers_to_check: list[dict] = [anc_node]
        anc_obj = _safe_from_display(graph, anc_node)
        _, tb_node = _read_ref_or_child_node(graph, anc_obj, anc_node, 'tabBar', cache, max_depth=2)
        if tb_node is not None:
            containers_to_check.insert(0, tb_node)
        _, tn_node = _read_ref_or_child_node(graph, anc_obj, anc_node, 'tabNavigator', cache, max_depth=1)
        if tn_node is not None and tn_node['address'] != anc_node['address']:
            containers_to_check.append(tn_node)
        for cont in containers_to_check:
            try:
                kids = graph.menu.children(cont)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                continue
            for ch in kids[:16]:
                if ch.get('own_visible') is False or ch.get('kind') != 'container':
                    continue
                if ch['address'] == node['address']:
                    continue
                ch_obj = _safe_from_display(graph, ch)
                if ch_obj is None:
                    continue
                ch_short = _safe_short_class_name(graph, ch_obj, cache)
                if 'PanelTab' not in ch_short and 'TabButton' not in ch_short:
                    continue
                tvals = _batch_fields(
                    graph,
                    ch_obj,
                    (('_highlighted', 'boolean'), ('_inFocus', 'boolean'), ('_toggled', 'boolean')),
                    cache,
                    single_fn=_read_field_fast,
                )
                is_active = (
                    tvals.get('_highlighted') is True
                    or tvals.get('_inFocus') is True
                    or tvals.get('_toggled') is True
                )
                if not is_active:
                    continue
                tab_lbl = _read_text_ref(graph, ch_obj, 'label', cache)
                if not tab_lbl:
                    lbl_child = _find_visible_child(graph, ch, ('label', 'labelField'), max_depth=2, max_nodes=12)
                    tab_lbl = _read_node_first_text(graph, lbl_child, max_nodes=6)
                if tab_lbl:
                    return tab_lbl
    return None


def _finite_number(val: object) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
        return float(val)
    return None


def _fmt_stepper_num(val: float | int | None) -> str | None:
    if val is None or isinstance(val, bool) or not math.isfinite(float(val)):
        return None
    f = float(val)
    if abs(f - round(f)) < 1e-6:
        return str(int(round(f)))
    return f'{f:.2f}'.rstrip('0').rstrip('.')


_RAW_NUMERIC_OR_RATIO_RE = re.compile(
    r'^(?:/\s*\d[\d,]*(?:\.\d+)?|\d[\d,]*(?:\.\d+)?(?:\s*/\s*\d[\d,]*(?:\.\d+)?)?)$'
)


def _read_numeric_stepper_texts(
    graph: DiscoveryPacket,
    node: dict,
    obj: dict | None,
    cache: UISessionCache | None,
) -> tuple[str, ...]:
    """Read current / max value (and optional title) from NumericStepper / DataStepper / LabelStepper subclasses."""
    cur_txt = _read_ref_or_child_text(graph, obj, node, 'currentValueField', cache, max_depth=4)
    max_txt = _read_ref_or_child_text(graph, obj, node, 'maxValueField', cache, max_depth=4)
    hdr_txt = (
        _read_ref_or_child_text(graph, obj, node, 'headerLabel', cache, max_depth=4)
        or _read_ref_or_child_text(graph, obj, node, '_titleField', cache, max_depth=4)
    )
    field_lbl = _read_ref_or_child_text(graph, obj, node, 'labelField', cache, max_depth=4)
    override_lbl: str | None = None
    slot_lbl: str | None = None
    if obj is not None:
        override_lbl = _clean_text_token(_read_string_field_fast(graph, obj, '_labelOverride', cache))
        slot_lbl = _clean_text_token(
            _read_string_field_fast(graph, obj, '_label', cache)
            or _read_string_field_fast(graph, obj, '_title', cache)
        )

    has_explicit_title = (hdr_txt is not None) or (slot_lbl is not None)
    cur_is_formatted_label = False
    lbl_txt = hdr_txt or slot_lbl
    if lbl_txt is not None:
        if cur_txt is None:
            if override_lbl:
                cur_txt = override_lbl
                cur_is_formatted_label = True
            elif field_lbl and field_lbl != lbl_txt:
                cur_txt = field_lbl
                cur_is_formatted_label = True
    else:
        lbl_txt = field_lbl
        if cur_txt is None and override_lbl:
            cur_txt = override_lbl
            cur_is_formatted_label = True

    max_from_field = max_txt is not None
    if obj is not None and (cur_txt is None or max_txt is None):
        num_specs: list[tuple[str, str]] = []
        if cur_txt is None:
            num_specs.extend((('_currValue', 'number'), ('_newValue', 'number')))
        if max_txt is None:
            num_specs.append(('_maxValue', 'number'))
        nvals = _batch_fields(
            graph, obj, tuple(num_specs), cache,
            single_fn=_read_field_fast, number_fn=_read_number_field,
        )
        for k in list(nvals):
            nvals[k] = _finite_number(nvals[k])
        int_specs: list[tuple[str, str]] = []
        if cur_txt is None and nvals.get('_currValue') is None:
            int_specs.append(('_currValue', 'int32'))
            if nvals.get('_newValue') is None:
                int_specs.append(('_newValue', 'int32'))
        if max_txt is None and nvals.get('_maxValue') is None:
            int_specs.append(('_maxValue', 'int32'))
        ivals = (
            _batch_fields(
                graph, obj, tuple(int_specs), cache,
                single_fn=_read_field_fast, number_fn=_read_number_field,
            )
            if int_specs else {}
        )
        if cur_txt is None:
            cv = nvals.get('_currValue')
            if cv is None:
                cv = ivals.get('_currValue')
            if cv is None:
                cv = nvals.get('_newValue')
            if cv is None:
                cv = ivals.get('_newValue')
            cur_txt = _fmt_stepper_num(cv)
        if max_txt is None:
            mv = nvals.get('_maxValue')
            if mv is None:
                mv = ivals.get('_maxValue')
            max_txt = _fmt_stepper_num(mv)

    if cur_txt is None and (has_explicit_title or lbl_txt is None):
        vis_texts, _ = _order_and_clean_texts(_collect_named_texts(graph, node, max_nodes=24))
        vis_vals = [t0 for t0 in vis_texts if t0 != lbl_txt]
        if vis_vals:
            cur_txt = vis_vals[0]
            cur_is_formatted_label = True
        elif obj is not None:
            cidx = _read_number_field(graph, obj, '_currIndex', cache)
            if cidx is None:
                cidx = _read_field_fast(graph, obj, '_currIndex', 'int32', cache)
            if cidx is not None and _fmt_stepper_num(cidx) is not None:
                cur_txt = _ordinal_text(int(round(float(cidx))) + 1)
                cur_is_formatted_label = True

    out: list[str] = []
    val_str: str | None = None
    if cur_txt and max_txt and (max_from_field or not cur_is_formatted_label):
        clean_max = max_txt.lstrip('/ ').strip()
        val_str = f'{cur_txt} / {clean_max}' if clean_max else cur_txt
    elif cur_txt:
        val_str = cur_txt
    elif lbl_txt:
        val_str = lbl_txt
        lbl_txt = None
    if lbl_txt and val_str:
        same_text = ''.join(lbl_txt.split()) == ''.join(val_str.split())
        stale_ratio_lbl = (not has_explicit_title) and bool(_RAW_NUMERIC_OR_RATIO_RE.match(lbl_txt.strip()))
        if not same_text and not stale_ratio_lbl:
            out.append(lbl_txt)
    if val_str:
        out.append(val_str)
    return tuple(out)


_SLIDER_CLASSES = frozenset({
    'SliderBase',
    'HSlider',
    'VSlider',
    'Slider',
    'SliderItemRenderer',
    'NavSlider',
    'SliderOption',
})


def _read_slider_texts(
    graph: DiscoveryPacket,
    node: dict,
    obj: dict | None,
    ancestors: tuple[tuple[dict, str | None], ...],
    cache: UISessionCache | None,
) -> tuple[str, ...]:
    """Read live numeric/percentage value (and sibling/slot label) from SliderBase subclasses."""
    if obj is None:
        return ()
    svals = _batch_fields(
        graph, obj,
        (('_currValue', 'number'), ('_value', 'number'), ('_minValue', 'number'),
         ('_maxValue', 'number'), ('_decimalPlaces', 'int32')),
        cache,
        single_fn=_read_field_fast,
        number_fn=_read_number_field,
    )
    for k in ('_currValue', '_value', '_minValue', '_maxValue'):
        svals[k] = _finite_number(svals.get(k))
    cur = svals.get('_currValue')
    if cur is None:
        cur = svals.get('_value')
    if cur is None:
        s_ints = _batch_fields(
            graph, obj,
            (('_currValue', 'int32'), ('_value', 'int32')),
            cache,
            single_fn=_read_field_fast,
            number_fn=_read_number_field,
        )
        cur = s_ints.get('_currValue')
        if cur is None:
            cur = s_ints.get('_value')
    if cur is None:
        return ()
    lo = svals.get('_minValue')
    hi = svals.get('_maxValue')
    dec = svals.get('_decimalPlaces')

    val_str: str
    if lo is not None and hi is not None and hi > lo:
        pct = max(0, min(100, int(round(((cur - lo) / (hi - lo)) * 100.0))))
        if abs(lo) < 1e-6 and abs(hi - 1.0) < 1e-6:
            val_str = f'{pct}%'
        elif abs(lo) < 1e-6 and abs(hi - 100.0) < 1e-6:
            val_str = f'{pct}%'
        else:
            if type(dec) is int and 0 <= dec <= 3:
                num_s = f'{cur:.{dec}f}' if dec > 0 else str(int(round(cur)))
            else:
                num_s = _fmt_stepper_num(cur) or str(cur)
            val_str = f'{num_s} ({pct}%)'
    else:
        val_str = _fmt_stepper_num(cur) or str(cur)

    lbl: str | None = None
    named_self = _collect_named_texts(graph, node, max_nodes=12)
    self_texts, _ = _order_and_clean_texts(named_self)
    if self_texts:
        lbl = self_texts[0]
    if not lbl:
        lbl = _clean_text_token(_read_string_field_fast(graph, obj, '_label', cache))
    if not lbl and ancestors:
        parent_node = ancestors[-1][0]
        if parent_node.get('kind') == 'container':
            try:
                for sib in graph.menu.children(parent_node)[:12]:
                    if sib['address'] == node['address'] or sib.get('own_visible') is False:
                        continue
                    sib_txt = _read_node_first_text(graph, sib, max_nodes=12)
                    if sib_txt and sib_txt != val_str:
                        lbl = sib_txt
                        break
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                pass
    if lbl and lbl != val_str:
        return (lbl, val_str)
    return (val_str,)
