"""Focused Scaleform display-node extraction and per-screen context enrichment."""
from __future__ import annotations

from typing import Any

from elite_access.native_client import NativeReadError
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform._i18n import _pick, _t
from native.hubs.scaleform.as3_data import read_control_data_context
from native.hubs.scaleform.companion import resolve_companion_input_context
from native.hubs.scaleform.dom import (
    _TABULAR_CONTAINER_CLASSES, _collect_named_texts,
    _collect_structured_texts, _find_ancestor, _find_icon_labels,
    _label_from_slot_metadata, _safe_from_display,
)
from native.hubs.scaleform.focus_extract_helpers import (
    _build_state_specs, _extract_outfitting_item_slot,
    _extract_outfitting_shop_item, _should_peek_map_ui_context,
)
from native.hubs.scaleform.focus_format import (
    _clean_text_token, _order_and_clean_texts, _resolve_section_or_popup,
)
from native.hubs.scaleform.focus_list import _resolve_scrolling_list_index
from native.hubs.scaleform.labels import (
    POPUP_LABELS, ROOT_PRIORITY, _ROW_CLASS_HINTS,
    _control_fallback_label, _is_interactive_control_class, _is_slider_class,
    _is_stepper_class, _short_class_name,
)
from native.hubs.scaleform.memory import _read_field_fast, _read_fields_fast
from native.hubs.scaleform.models import UIReadAborted, UISessionCache
from native.hubs.scaleform.slot_reflection import reflect_fallback_control_fields
from native.hubs.scaleform.screens._batch import _read_string_fields_fast
from native.hubs.scaleform.screens.avatar_commander import (
    _AVATAR_EDITOR_ROOTS, _COMMANDER_CREATION_ROOTS,
    _peek_avatar_editor_context, _peek_commander_creation_context,
)
from native.hubs.scaleform.screens.cockpit_panels import (
    _peek_dialog_panel_shim, _peek_help_popup_context, _peek_internal_panel_context,
    _peek_landing_popup_context, _peek_role_panel_screen_title,
)
from native.hubs.scaleform.screens.death_rebuy import _peek_death_insurance_context
from native.hubs.scaleform.screens.generic_layout import enrich_generic_ui_layout
from native.hubs.scaleform.screens.humanoid import (
    _peek_humanoid_boarding_context, _peek_humanoid_dialogue_context,
)
from native.hubs.scaleform.screens.location_details import _peek_location_details_focus
from native.hubs.scaleform.screens.map_focus_zones import extract_map_focus_context
from native.hubs.scaleform.screens.map_panels import _peek_map_button_details, _peek_map_rhs_summary
from native.hubs.scaleform.screens.map_ui import _peek_map_bookmark_panel_state, _peek_map_ui_context
from native.hubs.scaleform.screens.navigation import _peek_navigation_row
from native.hubs.scaleform.screens.new_commander import (
    _NEW_COMMANDER_WIZARD_ROOTS, _peek_new_commander_wizard_context,
)
from native.hubs.scaleform.screens.market import (
    market_details_lines, market_popup_context, market_row_place, market_row_texts, spoken_details,
)
from native.hubs.scaleform.screens.mission_board import contact_texts, mission_page_lines, mission_row_texts
from native.hubs.scaleform.screens.missions_and_codex import (
    _MISSION_DETAILS_CLASSES, _collect_mission_details_texts,
    _peek_codex_context, _peek_livery_context, _peek_mission_board_context,
    _peek_mission_board_wait_state,
)
from native.hubs.scaleform.screens.news_powerplay import (
    _peek_news_context, _peek_powerplay_context,
)
from native.hubs.scaleform.screens.options_controls import _peek_options_context
from native.hubs.scaleform.screens.stage2_social import (
    _peek_chat_window2_context,
    _peek_commander_log_context,
    _peek_session_report_context,
    _peek_squadrons_context,
)
from native.hubs.scaleform.screens.outfitting import _resolve_outfitting_section_context
from native.hubs.scaleform.screens.outfitting_helpers import (
    _peek_outfitting_group_label, _peek_outfitting_popup_context,
    _read_outfitting_group_or_category_texts,
)
from native.hubs.scaleform.screens.station_services import (
    _STATION_CONTACT_POPUP_CLASSES, _peek_ship_services_status, _peek_ship_shop_context,
    _peek_station_contact_context, _peek_station_menu_context, _peek_trade_cargo_context,
)
from native.hubs.scaleform.screens.text_input import _extract_text_input_context, _is_text_input_control
from native.hubs.scaleform.screens.widgets import (
    _LOCATION_BTN_TO_LABEL, _peek_location_panel_button_label,
    _peek_subpanel_active_title, _peek_subpanel_empty_notice,
    _read_numeric_stepper_texts, _read_slider_texts,
)


_WAIT_INDICATOR_NAMES = frozenset({'loading', 'intermediateIndicator', 'spinner'})


def _detect_generic_wait_state(
    graph: DiscoveryPacket,
    node: dict,
    ancestors: tuple[tuple[dict, str | None], ...],
    root_class: str | None,
    cache: UISessionCache | None,
    *,
    obj: dict | None = None,
    short_cls: str | None = None,
) -> bool:
    """Detect visible loading/spinner indicators or ShipBrowserScreen._shipLocationWaitState."""
    if root_class == 'ShipShop2App':
        sbs_obj: dict | None = None
        if short_cls == 'ShipBrowserScreen' or (node.get('name') or '') == 'shipBrowserScreen':
            sbs_obj = obj if obj is not None else _safe_from_display(graph, node)
        else:
            sbs = _find_ancestor(ancestors, classes=('ShipBrowserScreen',), names=('shipBrowserScreen',))
            if sbs is not None:
                sbs_obj = _safe_from_display(graph, sbs[0])
        if sbs_obj is not None and _read_field_fast(graph, sbs_obj, '_shipLocationWaitState', 'boolean', cache) is True:
            return True
    targets = [node]
    if ancestors:
        targets.append(ancestors[-1][0])
    for target in targets:
        try:
            children = graph.menu.children(target)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            continue
        for ch in children[:16]:
            if ch.get('own_visible') is False:
                continue
            if (ch.get('name') or '') in _WAIT_INDICATOR_NAMES:
                return True
    return False


def _extract_focused_node_hit(
    graph: DiscoveryPacket,
    node: dict,
    obj: dict,
    cls: str | None,
    *,
    cache: UISessionCache | None = None,
    root_class: str | None = None,
    section_name: str | None = None,
    section_label: str | None = None,
    popup_label: str | None = None,
    focused_index: int | None = None,
    ancestors: tuple[tuple[dict, str | None], ...] = (),
    start_node: dict | None = None,
    focus_locked: bool = False,
    focus_locked_above: int | None = None,
) -> dict[str, Any] | None:
    """Extract formatted texts, context, and control state from an already-focused node."""
    addr = node['address']
    node_name = node.get('name')
    short_cls = _short_class_name(cls)
    is_text_input = _is_text_input_control(graph, node, obj, cls, cache)
    # In MapUIApp (GMNameSearchComponent / Bookmark popups), entering keyboard edit mode may move focus
    # onto the inner InputFieldSkin or TextField child inside searchField/nameField; promote it back so
    # control_name/class stay stable across editing transitions and _hasResults hints apply cleanly.
    if root_class == 'MapUIApp' and node_name not in ('searchField', 'nameField'):
        ti_anc = _find_ancestor(
            ancestors,
            classes=('InputField', 'SearchInputField', 'PixelLimitInputField', 'PixelLimitInputfield'),
            names=('searchField', 'nameField'),
        )
        if ti_anc is not None:
            ti_node, ti_cls = ti_anc
            ti_obj = _safe_from_display(graph, ti_node)
            if ti_obj is not None:
                node = ti_node
                obj = ti_obj
                cls = ti_cls or cls
                addr = node['address']
                node_name = node.get('name')
                short_cls = _short_class_name(cls)
                is_text_input = True
    input_value: str | None = None
    is_editing = False
    is_wait_state = False
    ds_context: str | None = None
    extra_toggled: bool | None = None
    extra_expanded: bool | None = None
    reader_lines: tuple[str, ...] = ()

    if is_text_input:
        texts, description, input_value, is_editing = _extract_text_input_context(
            graph, node, obj, cls, ancestors, cache, root_class=root_class,
        )
    elif short_cls == 'MissionCategoryItem':
        # Avoid recursing into MissionCategoryItem's animated background/icon subtrees.
        named_texts: list[tuple[str, str]] = []
        try:
            for ch in graph.menu.children(node)[:8]:
                if ch.get('kind') == 'text' and ch.get('own_visible') is not False:
                    val = graph.menu.text(ch)
                    if isinstance(val, str) and val.strip():
                        named_texts.append((ch.get('name') or '', val))
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            pass
        # Prepend the active category header and empty notice from MissionManagementNew.
        for anc_node, anc_cls in reversed(ancestors):
            if _short_class_name(anc_cls) in ('MissionManagementNew', 'MissionPanel'):
                try:
                    for sib in graph.menu.children(anc_node)[:24]:
                        if sib.get('kind') != 'text' or sib.get('own_visible') is False:
                            continue
                        sname = sib.get('name') or ''
                        if sname in ('header', 'noMissions'):
                            val = graph.menu.text(sib)
                            if isinstance(val, str) and val.strip():
                                named_texts.append((sname, val))
                except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                    raise
                except Exception:
                    pass
                break
        texts, description = _order_and_clean_texts(named_texts)
    elif _is_stepper_class(short_cls):
        step_texts = _read_numeric_stepper_texts(graph, node, obj, cache)
        if step_texts:
            texts, description = step_texts, None
        else:
            named_texts = _collect_named_texts(graph, node, max_nodes=48)
            texts, description = _order_and_clean_texts(named_texts)
    elif _is_slider_class(short_cls):
        slider_texts = _read_slider_texts(graph, node, obj, ancestors, cache)
        if slider_texts:
            texts, description = slider_texts, None
        else:
            named_texts = _collect_named_texts(graph, node, max_nodes=48)
            texts, description = _order_and_clean_texts(named_texts)
    elif short_cls in _TABULAR_CONTAINER_CLASSES:
        texts, description = _collect_structured_texts(graph, node, max_nodes=160)
    elif (
        root_class == 'MapUIApp'
        and short_cls in ('VBox', 'Box', 'ScrollPane')
        and _find_ancestor(ancestors, names=('panelsContainer',)) is not None
    ):
        texts, description = _peek_map_rhs_summary(graph, ancestors)
    else:
        trunc: list[bool] = []
        named_texts = _collect_named_texts(graph, node, max_nodes=48, truncated_out=trunc)
        texts, description = _order_and_clean_texts(named_texts)
        if not texts and not description and trunc:
            texts, description = _collect_structured_texts(graph, node, max_nodes=160)

    # Fix 1a-outfitting: Outfitting3App ShopItem / ButtonWithDescription / ShopGroupButton / ShopCategoryItem / ItemSlot / SortOnComboBox / Popups.
    outfitting_slot_enabled: bool | None = None
    outfitting_slot_id: int | None = None
    outfitting_slots_state: dict[str, Any] | None = None
    outfitting_slot_in_equip_mode = False
    outfitting_slot_known_normal_mode = False
    if short_cls == 'ShopItem' and texts:
        texts, description = _extract_outfitting_shop_item(
            graph, obj, texts, description, ancestors, cache,
        )
    elif short_cls == 'ButtonWithDescription' and len(texts) == 2:
        sub_txt, title_txt = texts[0], texts[1]
        if len(sub_txt) > 24 and not description:
            texts = (title_txt,)
            description = sub_txt
        else:
            texts = (title_txt, sub_txt)
    elif short_cls in ('ShopGroupButton', 'ShopCategoryItem'):
        texts = _read_outfitting_group_or_category_texts(graph, node, obj, short_cls, texts, cache)
    elif root_class == 'Outfitting3App' and (short_cls == 'SortOnComboBox' or node_name == 'sortOnComboBox'):
        sort_lbl = 'Sort'
        combo_lbl = _pick('콤보상자', 'Combo box')
        prefix_toks = tuple(p for p in (sort_lbl, combo_lbl) if p not in texts)
        if prefix_toks:
            texts = prefix_toks + texts
    elif short_cls == 'ItemSlot':
        if len(texts) >= 2 and texts[0] == 'Class' and texts[1].isdigit():
            texts = (f'Class {texts[1]}',) + texts[2:]
        if root_class == 'Outfitting3App':
            slot_res = _extract_outfitting_item_slot(
                graph, obj, texts, description, ancestors, cache,
            )
            texts = slot_res['texts']
            description = slot_res['description']
            outfitting_slot_enabled = slot_res['slot_enabled']
            outfitting_slot_id = slot_res['slot_id']
            outfitting_slots_state = slot_res['slots_state']
            outfitting_slot_in_equip_mode = slot_res['in_equip_mode']
            outfitting_slot_known_normal_mode = slot_res['known_normal_mode']

    if root_class == 'Outfitting3App':
        texts, description = _peek_outfitting_popup_context(
            graph, node, short_cls, ancestors, texts, description, cache,
        )
        if popup_label is not None and node_name == 'sellButton' and any(
            'required module' in t.lower() for t in texts
        ):
            outfitting_slot_enabled = False
        if not texts:
            og_texts = _peek_outfitting_group_label(graph, ancestors, cache, btn_obj=obj)
            if og_texts:
                texts = og_texts
        if section_name is None and popup_label is None:
            o_sec_name, o_sec_label = _resolve_outfitting_section_context(
                graph, ancestors, short_cls, node_name, cache,
                slots_state=outfitting_slots_state,
                force_equip_mode=outfitting_slot_in_equip_mode,
                known_normal_mode=outfitting_slot_known_normal_mode,
            )
            if o_sec_name and o_sec_label:
                section_name, section_label = o_sec_name, o_sec_label

    # Fix 1a-map: MapUIApp (Galaxy Map / System Map / Orrery) icon buttons, search controls, drawers, sliders, and popups.
    if root_class == 'MapUIApp':
        if node_name == 'nextButton' and not texts:
            texts = (_pick('다음 검색 결과', 'Next search result'),)
        elif node_name == 'searchField' and not texts:
            texts = (_pick('검색창 비어 있음', 'Search field empty'),)
        elif short_cls in ('LHSMenuButton', 'RHSMenuButton') and (not texts or all(t.isdigit() for t in texts)):
            btn_toggled = _read_field_fast(graph, obj, '_toggled', 'boolean', cache)
            m_texts, m_desc = _peek_map_button_details(
                graph, ancestors, short_cls, btn_toggled, cache, btn_obj=obj,
            )
            if m_texts:
                badge_nums = tuple(t for t in texts if t.isdigit() and t not in m_texts)
                texts = m_texts + badge_nums
                if not description and m_desc:
                    description = m_desc
        elif not texts and short_cls in ('VBox', 'Box', 'ScrollPane'):
            rhs_texts, rhs_desc = _peek_map_rhs_summary(graph, ancestors)
            if rhs_texts:
                texts = rhs_texts
                if not description and rhs_desc:
                    description = rhs_desc
        if _should_peek_map_ui_context(node_name or '', short_cls, ancestors):
            section_label, popup_label, texts, description = _peek_map_ui_context(
                graph, node, obj, short_cls, ancestors, section_label, popup_label, texts, description, cache,
            )
            if popup_label is None:
                prefer_bm_summary = (
                    (node_name or '') in ('panelsViewStack', 'bookmarkList')
                    or short_cls in ('BookmarkListPanelComponent', 'ViewStack')
                    or (short_cls == 'VMenu' and (node_name or '') == '')
                )
                section_label, texts, description, is_wait_state = _peek_map_bookmark_panel_state(
                    graph, node, obj, short_cls, ancestors, section_label, texts, description, cache,
                    prefer_bookmark_summary=prefer_bm_summary,
                )

    # Stage 2 root-scoped AS3-verified extractors.
    if root_class == 'LiveryApp':
        texts, description = _peek_livery_context(
            graph, node, short_cls, ancestors, texts, description, cache,
        )
    elif root_class == 'CodexApp':
        section_label, texts, description = _peek_codex_context(
            graph, node, short_cls, ancestors, section_label, texts, description, cache,
        )
    elif root_class == 'StationContactApp':
        section_label, texts, description = _peek_station_contact_context(
            graph, node, short_cls, ancestors, section_label, texts, description, cache,
        )
    elif root_class == 'MissionBoardApp':
        wait_text = _peek_mission_board_wait_state(graph, ancestors, cache)
        if wait_text is not None:
            texts, description, is_wait_state = (wait_text,), None, True
        else:
            texts, description = _peek_mission_board_context(
                graph, node, short_cls, ancestors, texts, description, cache,
                check_wait_state=False,
            )
            if short_cls == 'MissionListButton':
                texts = mission_row_texts(graph, node, texts, cache)
            elif short_cls == 'ScrollPane' and _find_ancestor(ancestors, classes=('FactionInformationPanel',)):
                texts = contact_texts(texts)
            on_details = _find_ancestor(ancestors, classes=tuple(_MISSION_DETAILS_CLASSES)) is not None
            on_briefing = on_details and short_cls == 'Box'
            reader_lines = mission_page_lines(graph, short_cls, ancestors, cache, fresh=on_briefing)
            if on_briefing and reader_lines:
                texts, description = tuple(line.rstrip('.') for line in reader_lines), None
    elif root_class == 'TradeCargoMenu2App':
        market_popup = market_popup_context(graph, node, obj, short_cls, ancestors, texts, cache)
        market_row = market_row_texts(graph, node, obj, cache) if short_cls == 'MarketItem' else ()
        market_pane = (market_details_lines(graph, ancestors, cache)
                       if node_name == 'paneContents' and market_popup is None else ())
        if market_popup is not None:
            description = None
            texts, reader_lines = market_popup['texts'], market_popup['reader_lines']
            popup_label = market_popup['popup_label'] or popup_label
            section_name, section_label = market_popup['section_name'], market_popup['section_label']
        elif market_row:
            texts, description = market_row, None
            place = market_row_place(graph, obj, ancestors, focused_index, cache)
            if place is not None:
                section_name, section_label, focused_index = f'market:{place[0]}', place[1], place[2]
            reader_lines = market_details_lines(
                graph, ancestors, cache, name=market_row[0], token=place[0] if place else None)
        elif market_pane:
            texts, description, reader_lines = spoken_details(market_pane), None, market_pane
        else:
            if cache is not None:
                cache.market_details = None  # the tab may change from here, and its details with it
            texts, description = _peek_trade_cargo_context(
                graph, node, short_cls, ancestors, texts, description, cache,
            )
        if section_name is None and market_popup is None and popup_label is None:
            if node_name == 'paneContents':
                section_name = 'market_commodity_info'
                section_label = 'Commodity Details'
            elif short_cls == 'MarketItem':
                section_name = 'market_commodity_list'
                section_label = 'Commodities'
    elif root_class == 'ShipShop2App':
        texts, description = _peek_ship_shop_context(
            graph, node, short_cls, ancestors, texts, description, cache, obj=obj,
        )
    elif root_class == 'OptionScreen2App':
        popup_label, texts, description = _peek_options_context(
            graph, node, short_cls, ancestors, popup_label, texts, description, cache,
        )
    elif root_class == 'StationMenu2App':
        if (
            short_cls in _STATION_CONTACT_POPUP_CLASSES
            or node_name == 'contactsPopup'
            or _find_ancestor(
                ancestors,
                classes=_STATION_CONTACT_POPUP_CLASSES,
                names=('contactsPopup',),
            ) is not None
        ):
            section_label, texts, description = _peek_station_contact_context(
                graph, node, short_cls, ancestors, section_label, texts, description, cache,
            )
        popup_label, texts, description = _peek_station_menu_context(
            graph, node, ancestors, popup_label, texts, description, cache,
        )
    elif root_class == 'HelpPopupApp':
        section_label, popup_label, texts, description = _peek_help_popup_context(
            graph, node, ancestors, section_label, popup_label, texts, description, cache,
        )
    elif root_class == 'LandingPopupApp':
        section_label, popup_label, texts, description = _peek_landing_popup_context(
            graph, node, ancestors, section_label, popup_label, texts, description, cache,
        )
    elif root_class == 'CockpitInternalPanelApp':
        popup_label, texts, description = _peek_internal_panel_context(
            graph, node, short_cls, ancestors, popup_label, texts, description, cache,
        )
    elif root_class in _AVATAR_EDITOR_ROOTS:
        (
            section_name, section_label, popup_label, texts, description,
            extra_toggled, extra_expanded,
        ) = _peek_avatar_editor_context(
            graph, node, obj, short_cls, ancestors,
            section_name, section_label, popup_label, texts, description, cache,
            is_text_input=is_text_input, input_value=input_value,
        )
    elif root_class in _COMMANDER_CREATION_ROOTS:
        if root_class in _NEW_COMMANDER_WIZARD_ROOTS:
            section_name, section_label, texts, description, focused_index = _peek_new_commander_wizard_context(
                graph, node, obj, short_cls, ancestors, section_name, section_label,
                popup_label, texts, description, focused_index, cache,
            )
        popup_label, texts, description = _peek_commander_creation_context(
            graph, node, short_cls, ancestors, popup_label, texts, description, cache,
        )
    elif root_class == 'DeathInsuranceMenu2App':
        section_label, popup_label, texts, description = _peek_death_insurance_context(
            graph, node, short_cls, ancestors, section_label, popup_label, texts, description, cache,
        )
    elif root_class == 'NewsApp':
        section_label, popup_label, texts, description = _peek_news_context(
            graph, node, obj, short_cls, ancestors, section_label, popup_label, texts, description, cache,
        )
    elif root_class == 'PowerplayPledgeApp':
        section_label, popup_label, texts, description = _peek_powerplay_context(
            graph, node, obj, short_cls, ancestors, section_label, popup_label, texts, description, cache,
        )
    elif root_class == 'Squadrons2App':
        section_label, popup_label, texts, description, sq_wait = _peek_squadrons_context(
            graph, node, obj, short_cls, ancestors, section_label, popup_label, texts, description, cache,
        )
        if sq_wait:
            is_wait_state = True
    elif root_class == 'CommanderLogApp':
        section_label, popup_label, texts, description = _peek_commander_log_context(
            graph, node, obj, short_cls, ancestors, section_label, popup_label, texts, description, cache,
        )
    elif root_class == 'SessionReportApp':
        section_label, popup_label, texts, description = _peek_session_report_context(
            graph, node, obj, short_cls, ancestors, section_label, popup_label, texts, description, cache,
        )
    elif root_class == 'ChatWindow2App':
        section_label, popup_label, texts, description, chat_toggled = _peek_chat_window2_context(
            graph, node, obj, short_cls, ancestors, section_label, popup_label, texts, description, cache,
        )
        if chat_toggled is not None:
            extra_toggled = chat_toggled
    elif root_class == 'HumanoidBoardingPanelApp' or short_cls in ('HangerButton', 'SeatButton'):
        section_label, texts, description = _peek_humanoid_boarding_context(
            graph, node, obj, short_cls, ancestors, section_label, texts, description, cache,
        )
    elif root_class == 'HumanoidDialogueApp' or short_cls == 'DialogueOptionBtn':
        section_label, texts, description = _peek_humanoid_dialogue_context(
            graph, node, obj, short_cls, ancestors, section_label, texts, description, cache,
        )

    # ComboBox / ComboBoxItemRenderer: surface _menuVisible as expanded/collapsed state.
    if short_cls in ('ComboBox', 'ComboBoxItemRenderer'):
        if extra_expanded is None:
            mv_vals = _read_fields_fast(
                graph, obj,
                (('_menuVisible', 'boolean'), ('core.components:ComboBox::_menuVisible', 'boolean')),
                cache,
            )
            mv = mv_vals.get('_menuVisible')
            if mv is None:
                mv = mv_vals.get('core.components:ComboBox::_menuVisible')
            if isinstance(mv, bool):
                extra_expanded = mv
        if not texts:
            prompt_vals = _read_string_fields_fast(
                graph, obj, ('_defaultPrompt', 'core.components:ComboBox::_defaultPrompt'), cache,
            )
            prompt_raw = (
                prompt_vals.get('_defaultPrompt')
                or prompt_vals.get('core.components:ComboBox::_defaultPrompt')
            )
            prompt_txt = _clean_text_token(prompt_raw)
            if prompt_txt:
                texts = (prompt_txt,)

    # Fix 1a-chat: ChatWindowApp DialogPanelShim icon buttons ('Back'/'Delete') + full message body.
    if short_cls == 'DialogPanelButton' and not texts:
        dp_texts, dp_desc = _peek_dialog_panel_shim(graph, ancestors)
        if dp_texts:
            texts = dp_texts
        if not description and dp_desc:
            description = dp_desc

    # Fix 1a0: Starport Services bottom-right Ship Services icon buttons (DSStationButton)
    # display their active label ('Outfitting', 'Livery', 'Advanced Maintenance', 'Remote Workshop')
    # and status notice ('Unavailable', etc.) in StatusPanel.buttonNameLabel / notificationLabel.
    if not texts and short_cls == 'DSStationButton':
        svc_heading, svc_notice = _peek_ship_services_status(graph, ancestors, cache)
        if svc_heading:
            texts = (svc_heading, svc_notice) if svc_notice else (svc_heading,)

    # Live game-string peeks BEFORE hardcoded CONTROL_FALLBACK_LABELS / ICON_CLASS_LABELS:
    # 1) LocationPanelNew sibling labels (filtersLabel/galaxymapLabel/systemmapLabel/planetmapLabel).
    if not texts and node_name in _LOCATION_BTN_TO_LABEL:
        loc_lbl = _peek_location_panel_button_label(graph, ancestors, node_name, cache)
        if loc_lbl:
            texts = (loc_lbl,)

    # 2) RolePanel3App VerticalTab sibling screenTitleLabel (wins over RP_* icon fallbacks).
    if not texts and root_class == 'RolePanel3App' and short_cls == 'VerticalTab':
        rp_title = _peek_role_panel_screen_title(graph, ancestors)
        if rp_title:
            texts = (rp_title,)

    # 3) SubPanelContainer (ShipPanel / StatusPanel) active viewStack child titleField/title.
    if not texts and root_class in (None, 'CockpitInternalPanelApp'):
        sp_title = _peek_subpanel_active_title(graph, ancestors, cache)
        if sp_title:
            empty_notice = _peek_subpanel_empty_notice(graph, ancestors)
            texts = (sp_title, empty_notice) if empty_notice else (sp_title,)

    has_ctrl_fallback = _control_fallback_label(
        node_name, root_class=root_class, section_name=section_name,
    ) is not None

    # Fix 1a1: AS3 string_node metadata (_icon / _iconFrame / _groupName), e.g. Outfitting3App ItemSlotGroupButton.
    if not texts and not has_ctrl_fallback:
        slot_label = _label_from_slot_metadata(graph, obj, cache)
        if slot_label:
            texts = (slot_label,)

    # Data-First control _data / data hook before sibling/container fallbacks.
    if not texts and not has_ctrl_fallback and _is_interactive_control_class(short_cls):
        dc = read_control_data_context(graph, obj, cache)
        if dc:
            for dk in ('label', 'title', 'name', 'displayName', 'header', 'heading', 'text', 'tooltip'):
                dv = _clean_text_token(dc.get(dk))
                if dv:
                    texts = (dv,)
                    break
            if not description:
                for dk in ('tooltipDescription', 'description', 'subtitle', 'subTitle'):
                    dv = _clean_text_token(dc.get(dk))
                    if dv and dv not in texts:
                        description = dv
                        break
            ctx_raw = dc.get('context')
            if isinstance(ctx_raw, str) and ctx_raw.startswith('/'):
                ds_context = ctx_raw

    # Fix 1a: Single-pass BFS for exact and generic *Icon Flash asset classes.
    generic_icon_label: str | None = None
    if not texts and not has_ctrl_fallback:
        exact_icon, generic_icon_label = _find_icon_labels(graph, node, cache)
        if exact_icon:
            empty_notice = _peek_subpanel_empty_notice(graph, ancestors)
            texts = (exact_icon, empty_notice) if empty_notice else (exact_icon,)

    # Fix 1c0: MissionBoardApp scrollable MissionDetailsPanel / PassengerMissionDetailsPanel briefing Box ->
    # collect objective, location, time left, and reward from enclosing details panel BEFORE generic
    # sibling-label fallback (Fix 1b) so a single sibling labelField never truncates the briefing.
    # Also attach concise mission briefing as description on the initial 'Close' button
    # of CockpitExternalPanelApp's MissionDetailsPanel so opening a mission reads its details.
    if (not texts and not has_ctrl_fallback) or (
        root_class == 'CockpitExternalPanelApp'
        and not description
        and texts
        and texts[0].lower() == 'close'
    ):
        for anc_node, anc_cls in reversed(ancestors):
            if _short_class_name(anc_cls) in _MISSION_DETAILS_CLASSES:
                md_texts, md_desc = _collect_mission_details_texts(graph, anc_node, cache)
                if not texts and md_texts:
                    texts = md_texts
                    if not description and md_desc:
                        description = md_desc
                elif texts and (md_texts or md_desc):
                    briefing_parts = list(md_texts)
                    if md_desc:
                        briefing_parts.append(md_desc)
                    description = ', '.join(briefing_parts)
                break

    # Fix 1b: IconButton / IconOnlyButton with dynamic sibling label (e.g. Elite4CockpitServicesPanelApp
    # iconButtonLabel -> 'Go to hangar'/'Refuel', InfoPopup buttonsLabel -> 'Lock destination').
    if not texts and not has_ctrl_fallback:
        for anc_node, anc_cls in reversed(ancestors):
            if anc_node.get('kind') == 'container':
                try:
                    sib_children = graph.menu.children(anc_node)
                except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                    raise
                except Exception:
                    sib_children = ()
                for sib in sib_children[:24]:
                    if sib['address'] == addr or sib.get('own_visible') is False:
                        continue
                    sib_name = (sib.get('name') or '').lower()
                    if 'label' in sib_name and 'back' not in sib_name:
                        sib_texts, sib_desc = _order_and_clean_texts(
                            _collect_named_texts(graph, sib, max_nodes=32)
                        )
                        if sib_texts:
                            texts = sib_texts
                            if not description and sib_desc:
                                description = sib_desc
                            break
                if texts:
                    if popup_label is None:
                        for _pnode, pcls in reversed(ancestors):
                            pshort = _short_class_name(pcls)
                            if pshort in POPUP_LABELS or 'Popup' in pshort or 'Dialog' in pshort:
                                popup_label = POPUP_LABELS.get(pshort, POPUP_LABELS['InfoPopup'])
                                break
                    break
            anc_short = _short_class_name(anc_cls)
            if anc_short in POPUP_LABELS or 'Popup' in anc_short or 'Dialog' in anc_short:
                anc_texts, anc_desc = _order_and_clean_texts(_collect_named_texts(graph, anc_node, max_nodes=96))
                if anc_texts:
                    texts = anc_texts
                    if not description and anc_desc:
                        description = anc_desc
                    if popup_label is None:
                        popup_label = POPUP_LABELS.get(anc_short, POPUP_LABELS['InfoPopup'])
                    break

    # Details pop-up facts and body. Runs after Fix 1b, which finds the focused button's caption.
    if root_class == 'CockpitExternalPanelApp' and texts:
        texts, description = _peek_location_details_focus(graph, ancestors, short_cls, texts, description, cache)

    # Hypothesis C bounded AS3 slot reflection fallback for unlabelled controls (batch-only).
    reflected_enabled: bool | None = None
    reflected_toggled: bool | None = None
    if (
        not texts
        and not has_ctrl_fallback
        and not is_text_input
        and not is_wait_state
        and not ds_context
    ):
        reflected = reflect_fallback_control_fields(graph, obj, cls, cache)
        if reflected:
            if reflected['texts']:
                texts = reflected['texts']
            if not description and reflected['description']:
                description = reflected['description']
            if reflected['enabled'] is not None:
                reflected_enabled = reflected['enabled']
            if reflected['toggled'] is not None:
                reflected_toggled = reflected['toggled']
            if extra_expanded is None and reflected['expanded'] is not None:
                extra_expanded = reflected['expanded']

    # Fix 1b2: Generic *Icon class name fallback from the single-pass BFS above (e.g. PlayPauseIcon -> 'Play Pause').
    if not texts and generic_icon_label:
        texts = (generic_icon_label,)

    if not is_wait_state and (
        not texts
        or (root_class != 'MissionBoardApp' and short_cls in ('VBox', 'HBox', 'Box', 'Canvas'))
    ):
        is_wait_state = _detect_generic_wait_state(
            graph, node, ancestors, root_class, cache, obj=obj, short_cls=short_cls,
        )

    # Fix 1c: Summary / non-interactive container focus (e.g. SummaryPanel focused VBox) ->
    # collect visible summary texts from the enclosing section panel using row-preserving DFS.
    # Never replace an interactive control or DS-backed focus item with '항목 없음'.
    if (
        not texts
        and not has_ctrl_fallback
        and not is_wait_state
        and not ds_context
        and section_label is not None
        and not _is_interactive_control_class(short_cls)
    ):
        for anc_node, anc_cls in reversed(ancestors):
            if root_class == 'MapUIApp' and (
                (anc_node.get('name') or '') in ('leftHandPanel', 'rightHandPanel')
                or _short_class_name(anc_cls) in ('LeftHandPanel', 'RightHandPanel')
            ):
                continue
            sec_lbl, _ = _resolve_section_or_popup(anc_node.get('name'), anc_cls, root_class=root_class)
            if sec_lbl is not None and _short_class_name(anc_cls) not in _MISSION_DETAILS_CLASSES:
                sec_texts, sec_desc = _collect_structured_texts(graph, anc_node, max_nodes=120)
                if sec_texts:
                    texts = sec_texts[:12]
                    if not description and sec_desc:
                        description = sec_desc
                else:
                    texts = (_pick('항목 없음', 'No items'),)
                break

    # Fix 2: Sub-control inside a row (e.g. PowerListPriority inside PowerListRow) -> prepend row label.
    if ancestors and node_name in ('priority', 'active', 'toggle', 'checkbox'):
        for anc_node, anc_cls in reversed(ancestors[-3:]):
            anc_short = _short_class_name(anc_cls)
            if any(h in anc_short for h in _ROW_CLASS_HINTS):
                row_texts, _ = _order_and_clean_texts(_collect_named_texts(graph, anc_node, max_nodes=32))
                merged: list[str] = []
                for rt in row_texts:
                    if rt not in texts and rt not in merged:
                        merged.append(rt)
                if node_name == 'priority' and texts:
                    merged.append(_t('우선순위 {}', 'Priority {}', texts[0]))
                else:
                    merged.extend(t for t in texts if t not in merged)
                if merged:
                    texts = tuple(merged)
                break

    if focused_index is None and ancestors:
        focused_index = _resolve_scrolling_list_index(graph, node, short_cls, ancestors, cache)

    list_count: int | None = None
    if root_class and root_class not in ROOT_PRIORITY and ancestors:
        gen_ctx = enrich_generic_ui_layout(
            graph, node, short_cls, ancestors,
            section_name=section_name, section_label=section_label, popup_label=popup_label,
            texts=texts, description=description, focused_index=focused_index,
            reader_lines=reader_lines, cache=cache,
        )
        section_name = gen_ctx['section_name']
        section_label = gen_ctx['section_label']
        popup_label = gen_ctx.get('popup_label', popup_label)
        texts = gen_ctx['texts']
        description = gen_ctx['description']
        reader_lines = gen_ctx['reader_lines']
        list_count = gen_ctx['list_count']

    companion_desc, companion_texts = resolve_companion_input_context(
        graph, node, short_cls, ancestors, cache,
        focus_locked=focus_locked, focus_locked_above=focus_locked_above,
    )
    if companion_desc and not description:
        description = companion_desc

    if (
        is_text_input or is_wait_state or texts or companion_texts or has_ctrl_fallback
        or ds_context or description or short_cls not in ('Box', 'VBox', 'HBox', 'Canvas')
    ):
        if short_cls == 'LocationRow':
            texts, extra_toggled = _peek_navigation_row(
                graph, obj, texts, cache, ancestors=ancestors, index=focused_index,
            )
        state_specs = _build_state_specs(
            short_cls,
            root_class,
            is_text_input=is_text_input,
            extra_toggled=extra_toggled,
            extra_expanded=extra_expanded,
        )
        states = _read_fields_fast(graph, obj, state_specs, cache)
        enabled = states.get('_enabled')
        if enabled is None and reflected_enabled is not None:
            enabled = reflected_enabled
        if outfitting_slot_enabled is False:
            enabled = False
        if root_class == 'StationMenu2App' and 'Button' in short_cls:
            selectable = states.get('_selectable')
            has_unavail_text = any(t.strip().rstrip('.!').lower() == 'unavailable' for t in texts)
            if selectable is False or (selectable is None and has_unavail_text):
                enabled = False
            if enabled is False and has_unavail_text and len(texts) >= 2:
                filtered = tuple(t for t in texts if t.strip().rstrip('.!').lower() != 'unavailable')
                if filtered:
                    texts = filtered
        toggleable = states.get('_toggleable')
        toggled_raw = states.get('_toggled')
        toggled = toggled_raw if (toggleable is True or toggled_raw is True) else None
        if toggled is None and reflected_toggled is not None:
            if reflected_toggled is True or toggleable is True or any(
                tok in short_cls for tok in ('Toggle', 'CheckBox', 'Checkbox', 'Radio')
            ):
                toggled = reflected_toggled
        if extra_toggled is not None:
            toggled = extra_toggled
        expanded = states.get('_expanded')
        if extra_expanded is not None:
            expanded = extra_expanded
        if root_class == 'MapUIApp' and short_cls in ('LHSMenuButton', 'RHSMenuButton'):
            # MapUIApp drawer buttons inherit Toggle solely to highlight open menus.
            # Level-1 MenuButtonsAndPanelListComponent sets allowMultipleSelection=true
            # and flips _toggled on focus move alone before Space opens the subpanel.
            toggled = None
            in_level1_menu_list = _find_ancestor(
                ancestors,
                classes=('MenuButtonsAndPanelListComponent',),
                names=('menuButtonsList', 'menuBtnsLevel1'),
            ) is not None
            if extra_expanded is None and toggled_raw is True and not in_level1_menu_list:
                expanded = True
        map_focus_meta: dict[str, Any] | None = None
        if root_class == 'MapUIApp':
            map_focus_meta = extract_map_focus_context(
                graph,
                start_node,
                node,
                obj,
                short_cls,
                ancestors,
                section_name,
                popup_label,
                node_name,
                focused_index,
                expanded,
                cache,
            )
        return {
            'section_name': section_name,
            'section_label': section_label,
            'popup_label': popup_label,
            'control_name': node_name,
            'control_class': cls,
            'texts': texts,
            'description': description,
            'focused_index': focused_index,
            'list_count': list_count,
            'enabled': enabled,
            'toggled': toggled,
            'expanded': expanded,
            'is_text_input': is_text_input,
            'input_value': input_value,
            'is_editing': is_editing,
            'slot_id': outfitting_slot_id,
            'is_wait_state': is_wait_state,
            'class_path': tuple(
                c for c in (_short_class_name(a_cls) for _a, a_cls in ancestors) if c
            ) + ((short_cls,) if short_cls else ()),
            'map_focus_meta': map_focus_meta,
            'companion_texts': companion_texts,
            'focus_locked': bool(focus_locked),
            'ds_context': ds_context,
            'root_settled': None,
            'reader_lines': reader_lines,
        }
    return None
