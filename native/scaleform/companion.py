"""Global companion input-scope resolver for locked confirmation steppers and sliders."""
from __future__ import annotations

from elite_access.native_client import NativeReadError
from native.menu_discovery import DiscoveryPacket
from native.menu_watch_probe import PacketAnchorChanged
from native.scaleform.dom import (
    _find_ancestor,
    _read_ref_or_child_node,
    _read_ref_or_child_text,
    _safe_from_display,
)
from native.scaleform.focus_format import _clean_text_token
from native.scaleform.labels import (
    _is_slider_class,
    _is_stepper_class,
    _short_class_name,
)
from native.scaleform.memory import _read_field_fast, _read_number_field, _safe_short_class_name
from native.scaleform.models import UIReadAborted, UISessionCache
from native.scaleform.screens._batch import _read_refs_or_child_texts_batch
from native.scaleform.screens.widgets import (
    _finite_number,
    _fmt_stepper_num,
    _read_numeric_stepper_texts,
    _read_slider_texts,
)


def _is_companion_input_class(short_cls: str | None) -> bool:
    return _is_stepper_class(short_cls) or _is_slider_class(short_cls)
_CONFIRM_BUTTON_NAMES = frozenset({
    'confirmButton', 'cancelButton', 'confirmBtn', 'cancelBtn',
})
_COMPOUND_CONFIRM_CLASSES = (
    'ConfirmationDataDisplay',
    'LimpetPurchaseItem',
    'MaterialTransferConfirmationButton',
    'AbstractMaterialTransferConfirmSkin',
    'SearchAndRescuePanel',
)
_ALREADY_READ_CONFIRM_CLASSES = ('ConfirmationStepperButton', 'BuySellPopup')
_STEPPER_REF_FIELDS = (
    'additionalItemAsComp',
    'confirmDisplayStepper',
    'stepper',
    'quantityStepper',
    'numericStepper',
    'stockStepper',
)
_COST_REF_FIELDS = (
    'costField', 'priceLabel', 'totalValue', 'totalCost', 'costLabel', 'valueLabel',
)


def _compact_key(text: str) -> str:
    return ''.join(text.split()).casefold()


def _append_unique(out: list[str], seen: set[str], value: str | None) -> None:
    if not value:
        return
    cleaned = _clean_text_token(value)
    if not cleaned:
        return
    ck = _compact_key(cleaned)
    if ck and ck not in seen:
        seen.add(ck)
        out.append(cleaned)


def _read_stepper_with_delta(
    graph: DiscoveryPacket,
    st_node: dict,
    st_obj: dict | None,
    st_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    cache: UISessionCache | None,
) -> tuple[str, ...]:
    if _is_slider_class(st_cls):
        return _read_slider_texts(graph, st_node, st_obj, ancestors, cache)
    base = list(_read_numeric_stepper_texts(graph, st_node, st_obj, cache))
    if st_obj is not None and st_cls == 'LimpetStepper':
        cur = _finite_number(_read_number_field(graph, st_obj, '_currValue', cache))
        if cur is None:
            cur = _finite_number(_read_field_fast(graph, st_obj, '_currValue', 'int32', cache))
        start: float | None = None
        for sfld in ('_startValue', 'stationservices.components.ItemRenderers:LimpetStepper::_startValue'):
            start = _finite_number(_read_number_field(graph, st_obj, sfld, cache))
            if start is None:
                start = _finite_number(_read_field_fast(graph, st_obj, sfld, 'int32', cache))
            if start is not None:
                break
        if cur is not None and start is not None and abs(cur - start) >= 1e-6:
            delta_s = _fmt_stepper_num(cur - start)
            if delta_s:
                prefix = '+' if (cur - start) > 0 else ''
                delta_tok = f'{prefix}{delta_s}'
                if base:
                    base[-1] = f'{base[-1]} ({delta_tok})'
                else:
                    base.append(delta_tok)
    return tuple(base)


def _find_visible_companion_control(
    graph: DiscoveryPacket,
    scope_node: dict,
    scope_obj: dict | None,
    cache: UISessionCache | None,
    *,
    exclude_addr: int,
    max_depth: int = 4,
    max_nodes: int = 32,
) -> tuple[dict, dict | None, str] | None:
    """Locate a visible companion stepper or slider inside a confirmation scope."""
    for fld in _STEPPER_REF_FIELDS:
        ref_obj, ref_node = _read_ref_or_child_node(
            graph, scope_obj, scope_node, fld, cache, max_depth=2,
        )
        if ref_node is None or ref_node.get('own_visible') is False or ref_node['address'] == exclude_addr:
            continue
        if ref_obj is None or 'traits' not in ref_obj:
            ref_obj = _safe_from_display(graph, ref_node) or ref_obj
        rcls = _safe_short_class_name(graph, ref_obj, cache)
        if rcls:
            if not _is_companion_input_class(rcls):
                continue
            return ref_node, ref_obj, rcls
        if fld in ('additionalItemAsComp', 'confirmDisplayStepper', 'stockStepper'):
            eff_cls = 'LimpetStepper' if fld == 'additionalItemAsComp' else 'NumericStepper'
            return ref_node, ref_obj, eff_cls

    queue: list[tuple[dict, int]] = [(scope_node, 0)]
    seen: set[int] = set()
    while queue and len(seen) < max_nodes:
        cur, depth = queue.pop(0)
        addr = cur['address']
        if addr in seen or cur.get('own_visible') is False:
            continue
        seen.add(addr)
        if addr != scope_node['address'] and addr != exclude_addr and cur.get('kind') == 'container':
            cur_obj = _safe_from_display(graph, cur)
            if cur_obj is not None:
                ccls = _safe_short_class_name(graph, cur_obj, cache)
                if _is_companion_input_class(ccls):
                    return cur, cur_obj, ccls
        if depth < max_depth and cur.get('kind') == 'container':
            try:
                children = graph.menu.children(cur)[:20]
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                children = ()
            for ch in children:
                if ch['address'] not in seen:
                    queue.append((ch, depth + 1))
    return None


def _read_scope_cost_texts(
    graph: DiscoveryPacket,
    scope_node: dict,
    scope_obj: dict | None,
    cache: UISessionCache | None,
) -> list[str]:
    vals = _read_refs_or_child_texts_batch(
        graph, scope_obj, scope_node, _COST_REF_FIELDS, cache, max_depth=2,
    )
    out: list[str] = []
    seen: set[str] = set()
    for fld in _COST_REF_FIELDS:
        _append_unique(out, seen, vals.get(fld))
    return out


def read_confirmation_stepper_button_parts(
    graph: DiscoveryPacket,
    csb_node: dict,
    csb_obj: dict | None,
    cache: UISessionCache | None,
) -> tuple[str | None, tuple[str, ...]]:
    """Shared reader for ConfirmationStepperButton title and live stepper texts."""
    dt_obj, dt_node = _read_ref_or_child_node(
        graph, csb_obj, csb_node, 'confirmDisplayTitle', cache, max_depth=3,
    )
    title_txt: str | None = None
    if dt_obj is not None and isinstance(dt_obj.get('text'), str):
        title_txt = _clean_text_token(dt_obj['text'])
    if title_txt is None and dt_node is not None:
        title_txt = _read_ref_or_child_text(
            graph, dt_obj, dt_node, 'labelField', cache, max_depth=1,
        ) or _read_ref_or_child_text(
            graph, csb_obj, csb_node, 'confirmDisplayTitle', cache, max_depth=3,
        )
    elif title_txt is None:
        title_txt = _read_ref_or_child_text(
            graph, csb_obj, csb_node, 'confirmDisplayTitle', cache, max_depth=3,
        )
    st_obj, st_node = _read_ref_or_child_node(
        graph, csb_obj, csb_node, 'confirmDisplayStepper', cache, max_depth=3,
    )
    st_cls = _safe_short_class_name(graph, st_obj, cache) if st_obj is not None else 'NumericStepper'
    step_txts = (
        _read_stepper_with_delta(graph, st_node, st_obj, st_cls, (), cache)
        if st_node is not None else ()
    )
    return title_txt, step_txts


def _locate_locked_ancestor(
    graph: DiscoveryPacket,
    ancestors: tuple[tuple[dict, str | None], ...],
    focus_locked_above: int | None,
) -> tuple[dict, str | None] | None:
    if isinstance(focus_locked_above, int) and focus_locked_above > 0:
        for anc_node, anc_cls in reversed(ancestors):
            if anc_node.get('address') == focus_locked_above:
                return anc_node, anc_cls
            anc_obj = _safe_from_display(graph, anc_node)
            if anc_obj is not None and anc_obj.get('as3') == focus_locked_above:
                return anc_node, anc_cls
    return None


def resolve_companion_input_context(
    graph: DiscoveryPacket,
    node: dict,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    cache: UISessionCache | None,
    *,
    focus_locked: bool = False,
    focus_locked_above: int | None = None,
) -> tuple[str | None, tuple[str, ...]]:
    """Resolve live companion stepper/slider/cost readout while focus sits on a confirm/cancel button."""
    if not ancestors or _is_companion_input_class(short_cls):
        return None, ()
    node_name = node.get('name') or ''
    is_confirm_btn = node_name in _CONFIRM_BUTTON_NAMES or 'Confirmation' in short_cls

    if _find_ancestor(ancestors, classes=_ALREADY_READ_CONFIRM_CLASSES) is not None:
        return None, ()

    scope = _find_ancestor(ancestors, classes=_COMPOUND_CONFIRM_CLASSES)
    if scope is not None:
        s_node, s_cls = scope
        s_short = _short_class_name(s_cls)
        if s_short == 'SearchAndRescuePanel' and not is_confirm_btn and not focus_locked:
            return None, ()
    elif focus_locked or focus_locked_above is not None:
        scope = _locate_locked_ancestor(graph, ancestors, focus_locked_above)
        if scope is None:
            scope = ancestors[-1]
        s_node, s_cls = scope
        s_short = _short_class_name(s_cls)
    else:
        return None, ()

    s_obj = _safe_from_display(graph, s_node)
    parts: list[str] = []
    seen: set[str] = set()

    # For LimpetPurchaseItem / ConfirmationDataDisplay / MaterialTransfer / generic locked scope:
    orig_node, orig_obj = s_node, s_obj
    found = _find_visible_companion_control(
        graph, s_node, s_obj, cache, exclude_addr=node['address'],
    )
    if found is None and s_short == 'ConfirmationDataDisplay':
        parent_lpi = _find_ancestor(ancestors, classes=('LimpetPurchaseItem',))
        if parent_lpi is not None:
            p_node, _ = parent_lpi
            p_obj = _safe_from_display(graph, p_node)
            found = _find_visible_companion_control(
                graph, p_node, p_obj, cache, exclude_addr=node['address'],
            )
            if found is not None:
                s_node, s_obj = p_node, p_obj

    if found is None:
        return None, ()

    c_node, c_obj, c_cls = found
    step_txts = _read_stepper_with_delta(graph, c_node, c_obj, c_cls, ancestors, cache)
    for tok in step_txts:
        _append_unique(parts, seen, tok)
    cost_scopes = [(orig_node, orig_obj)]
    if s_node['address'] != orig_node['address']:
        cost_scopes.append((s_node, s_obj))
    for cn, co in cost_scopes:
        for cost_tok in _read_scope_cost_texts(graph, cn, co, cache):
            _append_unique(parts, seen, cost_tok)
    if not parts:
        return None, ()
    return None, tuple(parts)
