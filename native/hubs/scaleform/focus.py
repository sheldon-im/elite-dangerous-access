"""Top-level read-only Scaleform UI focus reader (`read_active_ui_focus`)."""
from __future__ import annotations

import math
from typing import Any

from elite_access.native_client import NativeReadError
from native.hubs.scaleform.constants import BUILD_ID, is_scaleform_build_supported
from native.collector.packet_session import Limits, identity_key, number
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform.watch_reads import ModuleWatchReads
from native.hubs.scaleform._i18n import _pick
from native.hubs.scaleform.dom import (
    _collect_named_texts,
    _collect_structured_texts,
    _find_visible_child,
    _read_node_first_text,
    _read_ref_or_child_node,
    _read_ref_or_child_text,
    _safe_from_display,
)
from native.hubs.scaleform.focus_format import _order_and_clean_texts
from native.hubs.scaleform.focus_manager import _read_focus_via_focus_manager
from native.hubs.scaleform.focus_popups import _read_hud_popup_focused_as3
from native.hubs.scaleform.focus_walk import _walk_focus_tree
from native.hubs.scaleform.labels import (
    GUI_FOCUS_TO_ROOT,
    POPUP_LABELS,
    _control_fallback_label,
    _control_role_label,
)
from native.hubs.scaleform.memory import (
    _display_node_with_name,
    _read_fields_fast,
    _read_reference_fast,
    _read_references_fast,
)
from native.hubs.scaleform.models import UIFocusSnapshot, UIReadAborted, UISessionCache
from native.hubs.scaleform.resources import _finish_packet
from native.hubs.scaleform.root_select import _select_active_root
from native.hubs.scaleform.screens._batch import _batch_from_display, _read_refs_or_child_texts_batch
from native.hubs.scaleform.screens.humanoid_wheel import extract_humanoid_wheel_focus
from native.hubs.scaleform.screens.map_focus_zones import extract_map_canvas_context
from native.hubs.scaleform.screens.map_ui import (
    _read_galaxy_map_labels_overlay,
    _read_map_selection_fallback,
)
from native.hubs.scaleform.screens.widgets import _NUMERIC_PROGRESS_RE


def _read_dialog_box_focus(
    graph: DiscoveryPacket,
    root: dict,
    start_node: dict | None,
    cache: UISessionCache | None,
) -> dict[str, Any] | None:
    """Read DialogBoxApp._dialogBox title, body, countdown, and focused DialogButton.

    components::DialogButton inherits flash.display::MovieClip (no _isFocused slot);
    focus is tracked on DialogButtonList._focusInputHandler._focusedItem or _current.
    """
    db_obj, db_node = _read_ref_or_child_node(graph, root, start_node, '_dialogBox', cache, max_depth=2)
    if db_obj is None and db_node is None and start_node is not None:
        db_node = _find_visible_child(graph, start_node, ('dialogBox', 'DialogBox'), max_depth=2)
        db_obj = _safe_from_display(graph, db_node)
    if db_obj is None and db_node is None:
        return None

    db_texts = _read_refs_or_child_texts_batch(
        graph, db_obj, db_node, ('titleField', 'dialogText', 'countdownTime'), cache, max_depth=3,
    )
    title = db_texts['titleField']
    body = db_texts['dialogText']
    countdown = db_texts['countdownTime']

    dbl_obj, dbl_node = _read_ref_or_child_node(graph, db_obj, db_node, 'dialogButtonList', cache, max_depth=3)
    buttons: list[tuple[dict, dict | None, str]] = []
    focused_idx: int | None = None
    if dbl_obj is not None or dbl_node is not None:
        focused_as3 = (
            _read_hud_popup_focused_as3(graph, dbl_obj, cache, handler_field='_focusInputHandler')
            if dbl_obj is not None
            else None
        )
        cur_idx: int | None = None
        if dbl_obj is not None:
            idx_vals = _read_fields_fast(
                graph, dbl_obj, (('_current', 'int32'), ('_focusedIndex', 'int32')), cache,
            )
            cur_idx = idx_vals.get('_current')
            if type(cur_idx) is not int or cur_idx < 0:
                cur_idx = idx_vals.get('_focusedIndex')

        _cnt_obj, btn_container = _read_ref_or_child_node(graph, dbl_obj, dbl_node, '_content', cache, max_depth=1)
        if btn_container is None:
            btn_container = dbl_node

        if btn_container is not None and btn_container.get('kind') == 'container':
            try:
                raw_kids = graph.menu.children(btn_container)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                raw_kids = ()
            vis_kids = [
                kid for kid in raw_kids[:12]
                if kid.get('kind') == 'container' and kid.get('own_visible') is not False
            ]
            k_objs = _batch_from_display(graph, vis_kids) if vis_kids else []
            for kid, k_obj in zip(vis_kids, k_objs):
                k_lbl = _read_ref_or_child_text(graph, k_obj, kid, 'labelField', cache, max_depth=2)
                if not k_lbl:
                    k_lbl = _read_node_first_text(graph, kid, max_nodes=12)
                if k_lbl:
                    buttons.append((kid, k_obj, k_lbl))

        if focused_as3 is not None:
            for idx, (_knode, kobj, _klbl) in enumerate(buttons):
                if kobj is not None and kobj.get('as3') == focused_as3:
                    focused_idx = idx
                    break
        if focused_idx is None and type(cur_idx) is int and 0 <= cur_idx < len(buttons):
            focused_idx = cur_idx
        if focused_idx is None and len(buttons) == 1:
            focused_idx = 0

    if focused_idx is not None and 0 <= focused_idx < len(buttons):
        btn_node, btn_obj, btn_lbl = buttons[focused_idx]
        texts_list = [btn_lbl]
        if countdown and countdown != btn_lbl and not _NUMERIC_PROGRESS_RE.match(countdown):
            texts_list.append(countdown)
        return {
            'section_name': None,
            'section_label': None,
            'popup_label': title,
            'control_name': f'dialog_button_{focused_idx}',
            'control_class': 'components::DialogButton',
            'texts': tuple(texts_list),
            'description': body,
            'focused_index': focused_idx if len(buttons) > 1 else None,
            'enabled': True,
            'toggled': None,
            'expanded': None,
            'is_text_input': False,
            'input_value': None,
        }

    # Indeterminate / buttonless DialogBox (e.g. Loading game or server notice)
    info_texts = [t for t in (title, countdown) if t and not _NUMERIC_PROGRESS_RE.match(t)]
    if not info_texts and body:
        info_texts = [body]
        body = None
    if not info_texts:
        return None
    return {
        'section_name': None,
        'section_label': None,
        'popup_label': None,
        'control_name': 'dialogBox',
        'control_class': 'components::DialogBox',
        'texts': tuple(info_texts),
        'description': body,
        'focused_index': None,
        'enabled': None,
        'toggled': None,
        'expanded': None,
        'is_text_input': False,
        'input_value': None,
    }


_FM_AUTHORITATIVE_NULL_ROOTS = frozenset({'MapUIApp'})


def _read_active_ui_focus_once(
    session,
    *,
    game: dict,
    gui_focus: int | None,
    cache: UISessionCache | None,
    limits: Limits,
    should_abort,
) -> tuple[UIFocusSnapshot | None, bool]:
    """Execute one bounded UI focus packet; returns (snapshot, retryable_anchor_race)."""
    io = ModuleWatchReads(session, limits, emit=None)
    if callable(should_abort):
        _orig_read = io.read
        _abort_tick = [0]

        def _check_abort():
            if should_abort():
                raise UIReadAborted()

        def _abortable_read(*key):
            _abort_tick[0] += 1
            if (_abort_tick[0] & 0xF) == 0 and should_abort():
                raise UIReadAborted()
            return _orig_read(*key)

        io.read = _abortable_read
        io._check_abort = _check_abort
    io.pending_late_texts = []
    io.pending_text_validators = []

    if getattr(session, 'supports_fast_packet', False) is True:
        session.begin(limits.max_requests, math.ceil(limits.max_seconds * 1000), fast=True)
    else:
        session.begin(limits.max_requests, math.ceil(limits.max_seconds * 1000))
    chosen = None
    hit = None
    dialog_extra_texts: tuple[str, ...] = ()
    dialog_extra_desc: str | None = None
    dialog_structured = False
    empty_section_fallback: tuple[str, str, tuple[str, ...]] | None = None
    map_selection_fallback: tuple[str | None, str | None, tuple[str, ...], str | None] | None = None
    map_canvas_meta: dict[str, Any] | None = None
    options_dialog_fallback: tuple[str | None, tuple[str, ...]] | None = None
    screen_text_fallback: tuple[tuple[str, ...], str | None] | None = None
    resolved_screen_label: str | None = None
    packet_end = None
    aborted = False
    failed = False
    anchor_raced = False
    fast_hit = False
    try:
        chosen = _select_active_root(io, session.module_base, gui_focus=gui_focus, cache=cache)
        if chosen is not None:
            _prio, cls, screen_kind, screen_label, graph, chain, root = chosen
            pre_hit = getattr(io, '_pre_extracted_focus_hit', None)
            if isinstance(pre_hit, dict):
                hit = pre_hit
            fast_hit = bool(getattr(io, '_active_root_fast_hit', False))
            resolved_screen_label = screen_label
            map_is_system = False
            if cls == 'MapUIApp':
                if gui_focus == 6:
                    resolved_screen_label = GUI_FOCUS_TO_ROOT[6][1]
                    map_is_system = False
                elif gui_focus == 7:
                    resolved_screen_label = GUI_FOCUS_TO_ROOT[7][1]
                    map_is_system = True
                elif gui_focus == 8:
                    resolved_screen_label = GUI_FOCUS_TO_ROOT[8][1]
                    map_is_system = True
            section_seen: list[tuple[dict, str, str]] = []
            hud_popup_seen: list[dict[str, Any]] = []
            start_node = None
            root_disp = number(chain['root'])
            root_node = (
                _display_node_with_name(graph, root_disp, path=[])
                if root_disp in graph.nodes
                else None
            )
            check_abort = getattr(io, '_check_abort', None)
            if callable(check_abort):
                check_abort()
            if cls == 'DialogBoxApp' and root_node is not None:
                dlg_hit = _read_dialog_box_focus(graph, root, root_node, cache)
                if dlg_hit is not None:
                    hit = dlg_hit
                    dialog_structured = True
                    start_node = root_node
            elif cls == 'HumanoidHUDApp':
                if hit is None:
                    hit = extract_humanoid_wheel_focus(graph, root, cache)
                if isinstance(hit, dict) and hit.get('screen_label'):
                    resolved_screen_label = str(hit['screen_label'])
                dialog_structured = True

            if hit is None and cls != 'HumanoidHUDApp':
                # Fast O(1) focus lookup via FocusManager.instance._currentFocus (fail-closed).
                hit = _read_focus_via_focus_manager(
                    graph, chain=chain, root=root, root_class=cls, cache=cache,
                    section_seen=section_seen, hud_popup_seen=hud_popup_seen,
                )
            need_start_node = (
                not dialog_structured
                and (
                    hit is None
                    or screen_kind == 'dialog'
                    or (cls == 'MapUIApp' and gui_focus not in (6, 7, 8))
                )
            )
            if need_start_node:
                content_refs = _read_references_fast(graph, root, ('_content', 'content'), cache)
                content = content_refs.get('_content') or content_refs.get('content')
                if content is not None and content['display'] in graph.nodes:
                    start_node = _display_node_with_name(graph, content['display'], path=[])
                else:
                    start_node = root_node if root_node is not None else _display_node_with_name(graph, root_disp, path=[])
                    # MapUIApp root has no _content/content slot; its components::Content is root.children[0].
                    if cls == 'MapUIApp':
                        try:
                            rkids = graph.menu.children(start_node)
                            for rkid in rkids[:4]:
                                if rkid.get('kind') == 'container' and rkid.get('own_visible') is not False:
                                    start_node = rkid
                                    break
                        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                            raise
                        except Exception:
                            pass
                if cls == 'MapUIApp' and gui_focus not in (6, 7, 8):
                    try:
                        c_obj = graph.from_display(start_node['address'], start_node['owner_slot'])
                        sm_ov = _read_reference_fast(graph, c_obj, 'systemMapOverlay', cache)
                        map_is_system = bool(sm_ov is not None and sm_ov.get('own_visible') is True)
                    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                        raise
                    except Exception:
                        map_is_system = False
                    resolved_screen_label = GUI_FOCUS_TO_ROOT[7 if map_is_system else 6][1]
                if cls == 'DialogBoxApp' and start_node is not None and start_node is not root_node:
                    dlg_hit = _read_dialog_box_focus(graph, root, start_node, cache)
                    if dlg_hit is not None:
                        hit = dlg_hit
                        dialog_structured = True
            if hit is None and start_node is not None:
                if cls in _FM_AUTHORITATIVE_NULL_ROOTS and getattr(io, '_focus_manager_verified_null', False) is True:
                    pass
                else:
                    if callable(check_abort):
                        check_abort()
                    hit = _walk_focus_tree(
                        graph, start_node, cache=cache, root_class=cls,
                        section_seen=section_seen, hud_popup_seen=hud_popup_seen,
                    )
            if hit is None and hud_popup_seen:
                for hp_entry in hud_popup_seen:
                    fb_hit = hp_entry.get('fallback_hit')
                    if fb_hit is not None:
                        hit = fb_hit
                        break
            if hit is None and cls == 'MapUIApp' and start_node is not None:
                labels_overlay = _read_galaxy_map_labels_overlay(io, session.module_base, cache)
                if labels_overlay is not None:
                    map_selection_fallback = _read_map_selection_fallback(
                        graph, start_node, cache, is_system_map=map_is_system, labels_overlay=labels_overlay,
                    )
                else:
                    map_selection_fallback = _read_map_selection_fallback(
                        graph, start_node, cache, is_system_map=map_is_system,
                    )
                map_canvas_meta = extract_map_canvas_context(graph, start_node, cache)
            elif hit is None and cls == 'OptionScreen2App' and start_node is not None:
                start_obj = _safe_from_display(graph, start_node)
                db_obj, db_node = _read_ref_or_child_node(graph, start_obj, start_node, 'dialogBox', cache, max_depth=2)
                if db_obj is not None or db_node is not None:
                    dt = _read_ref_or_child_text(graph, db_obj, db_node, 'title', cache, max_depth=4)
                    db = _read_ref_or_child_text(graph, db_obj, db_node, 'dialog', cache, max_depth=4)
                    fb_list = [tok for tok in (db,) if tok]
                    if not fb_list and dt:
                        fb_list = [dt]
                    if fb_list:
                        options_dialog_fallback = (dt or POPUP_LABELS['dialogBox'], tuple(fb_list))
            elif hit is None and screen_kind == 'cockpit_panel' and section_seen and not hud_popup_seen:
                sec_node, sec_name, sec_label = section_seen[-1]
                sec_texts, _ = _order_and_clean_texts(_collect_named_texts(graph, sec_node, max_nodes=36))
                empty_section_fallback = (
                    sec_name, sec_label, sec_texts[:4] if sec_texts else (_pick('항목 없음', 'No items'),),
                )
            elif (hit is None
                  and screen_kind in ('commander_creation', 'dialog_overlay', 'menu', 'main_menu')
                  and start_node is not None):
                st_texts, st_desc = _collect_structured_texts(graph, start_node, max_nodes=96)
                clean_st = tuple(
                    t for t in st_texts if t and not _NUMERIC_PROGRESS_RE.match(t)
                )[:6]
                if clean_st:
                    screen_text_fallback = (clean_st, st_desc)
            if screen_kind == 'dialog' and not dialog_structured and start_node is not None:
                d_texts, d_desc = _order_and_clean_texts(_collect_named_texts(graph, start_node, max_nodes=40))
                dialog_extra_texts = d_texts
                dialog_extra_desc = d_desc
    except PacketAnchorChanged:
        anchor_raced = True
        if cache is not None:
            cache.active_root_fast = None
    except UIReadAborted:
        aborted = True
        raise
    except BaseException:
        failed = True
        raise
    finally:
        packet_end = _finish_packet(session, discard_only=(aborted or failed or anchor_raced))

    if anchor_raced:
        return None, True

    if (not isinstance(packet_end, dict)
            or packet_end.get('validated') is not True
            or packet_end.get('identity_and_file_verified_at_end') is not True
            or chosen is None):
        return None, False

    _prio, cls, screen_kind, screen_label, _graph, _chain, _root = chosen
    effective_screen_label = resolved_screen_label or screen_label
    if hit is None:
        if map_selection_fallback is not None:
            m_sec_name, m_sec_label, m_texts, m_desc = map_selection_fallback
            return UIFocusSnapshot(
                screen_kind=screen_kind,
                root_class=cls,
                screen_label=effective_screen_label,
                section_name=m_sec_name,
                section_label=m_sec_label,
                popup_label=None,
                control_name='map_selection',
                control_class=cls,
                texts=m_texts,
                description=m_desc,
                gui_focus=gui_focus,
                validated=True,
                elapsed_ms=packet_end.get('elapsed_ms', 0),
                request_count=io.count,
                map_focus_meta=map_canvas_meta,
            ), False
        if options_dialog_fallback is not None:
            od_popup, od_texts = options_dialog_fallback
            return UIFocusSnapshot(
                screen_kind=screen_kind,
                root_class=cls,
                screen_label=effective_screen_label,
                section_name=None,
                section_label=None,
                popup_label=od_popup,
                control_name='dialogBox',
                control_class='frontend.components::DialogBox',
                texts=od_texts,
                gui_focus=None,
                validated=True,
                elapsed_ms=packet_end.get('elapsed_ms', 0),
                request_count=io.count,
            ), False
        if screen_kind == 'dialog' and (dialog_extra_texts or dialog_extra_desc):
            status_texts = tuple(
                t for t in dialog_extra_texts if not _NUMERIC_PROGRESS_RE.match(t)
            )
            if not status_texts and dialog_extra_desc:
                status_texts = (dialog_extra_desc,)
                dialog_extra_desc = None
            if not status_texts:
                return None, False
            return UIFocusSnapshot(
                screen_kind=screen_kind,
                root_class=cls,
                screen_label=effective_screen_label,
                section_name=None,
                section_label=None,
                popup_label=None,
                control_name=None,
                control_class=cls,
                texts=status_texts,
                description=dialog_extra_desc,
                gui_focus=gui_focus if screen_kind in ('cockpit_panel', 'station_service', 'map_ui', 'codex', 'generic_ui') else None,
                validated=True,
                elapsed_ms=packet_end.get('elapsed_ms', 0),
                request_count=io.count,
            ), False
        if empty_section_fallback is not None:
            sec_name, sec_label, fb_texts = empty_section_fallback
            return UIFocusSnapshot(
                screen_kind=screen_kind,
                root_class=cls,
                screen_label=effective_screen_label,
                section_name=sec_name,
                section_label=sec_label,
                popup_label=None,
                control_name=None,
                control_class=cls,
                texts=fb_texts,
                gui_focus=gui_focus,
                validated=True,
                elapsed_ms=packet_end.get('elapsed_ms', 0),
                request_count=io.count,
            ), False
        if screen_text_fallback is not None:
            fb_texts, fb_desc = screen_text_fallback
            return UIFocusSnapshot(
                screen_kind=screen_kind,
                root_class=cls,
                screen_label=effective_screen_label,
                section_name=None,
                section_label=None,
                popup_label=None,
                control_name=None,
                control_class=cls,
                texts=fb_texts,
                description=fb_desc,
                gui_focus=None,
                validated=True,
                elapsed_ms=packet_end.get('elapsed_ms', 0),
                request_count=io.count,
            ), False
        if fast_hit and cache is not None:
            cache.active_root_fast = None
        return None, False

    texts = hit['texts']
    if screen_kind == 'dialog' and dialog_extra_texts:
        merged = list(texts)
        for dt in dialog_extra_texts:
            if dt not in merged:
                merged.append(dt)
        texts = tuple(merged)

    is_ti = bool(hit.get('is_text_input', False))
    unlabelled = False
    is_wait = bool(hit.get('is_wait_state', False))
    description = hit['description']
    companion_texts = tuple(hit.get('companion_texts') or ())
    ds_context = hit.get('ds_context')
    focus_locked = bool(hit.get('focus_locked', False))
    root_settled = hit.get('root_settled')
    has_ctrl_fb = _control_fallback_label(
        hit.get('control_name'), root_class=cls, section_name=hit.get('section_name'),
    ) is not None
    if not (is_ti or is_wait or texts or companion_texts or ds_context or description or has_ctrl_fb):
        # Never silent: speak the control's role instead of dropping the focus change,
        # and mark it so the session log records a ui_focus_unlabelled event.
        texts = (_control_role_label(hit.get('control_class')),)
        unlabelled = True
    elif not texts and not is_ti and not is_wait and not companion_texts and not ds_context and not has_ctrl_fb and description:
        texts = (description,)
        description = None

    return UIFocusSnapshot(
        screen_kind=screen_kind,
        root_class=cls,
        screen_label=effective_screen_label,
        section_name=hit['section_name'],
        section_label=hit['section_label'],
        popup_label=hit['popup_label'],
        control_name=hit['control_name'],
        control_class=hit['control_class'],
        texts=texts,
        description=description,
        focused_index=hit['focused_index'],
        list_count=hit.get('list_count'),
        enabled=hit['enabled'],
        toggled=hit['toggled'],
        expanded=hit['expanded'],
        gui_focus=gui_focus if screen_kind in ('cockpit_panel', 'station_service', 'map_ui', 'codex', 'generic_ui') else None,
        validated=True,
        elapsed_ms=packet_end.get('elapsed_ms', 0),
        request_count=io.count,
        is_text_input=is_ti,
        input_value=hit.get('input_value'),
        is_editing=bool(hit.get('is_editing', False)),
        slot_id=hit.get('slot_id'),
        is_wait_state=bool(hit.get('is_wait_state', False)),
        unlabelled=unlabelled,
        class_path=tuple(hit.get('class_path') or ()) if unlabelled else (),
        map_focus_meta=hit.get('map_focus_meta'),
        companion_texts=companion_texts,
        focus_locked=focus_locked,
        ds_context=ds_context,
        root_settled=root_settled,
        reader_lines=tuple(hit.get('reader_lines') or ()),
    ), False


def read_active_ui_focus(
    session,
    *,
    game: dict,
    gui_focus: int | None = None,
    cache: UISessionCache | None = None,
    limits: Limits | None = None,
    should_abort=None,
) -> UIFocusSnapshot | None:
    """Read the active focused UI element across all supported Scaleform roots in one packet."""
    if identity_key(session.game) != identity_key(game) or not is_scaleform_build_supported(session.build_id):
        raise ValueError('scaleform_ui_handler_identity_mismatch')

    if cache is not None and cache.module_base != session.module_base:
        cache.clear(session.module_base)

    limits = limits or Limits(
        max_requests=8000, max_seconds=3.0, max_nodes=2048, max_depth=32, max_children=256,
    )
    for _attempt in range(2):
        snap, raced = _read_active_ui_focus_once(
            session, game=game, gui_focus=gui_focus, cache=cache,
            limits=limits, should_abort=should_abort,
        )
        if not raced:
            return snap
        if callable(should_abort) and should_abort():
            raise UIReadAborted()
    return None
