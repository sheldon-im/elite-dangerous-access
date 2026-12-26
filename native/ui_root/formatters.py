"""Bilingual (KO/EN) UI root context formatters and Scaleform focus enrichment."""
from __future__ import annotations

import re

from elite_access.i18n import current_language
from .views import (
    ExternalPanelRootView,
    MapUIRootView,
    MissionBoardRootView,
    MissionDetailView,
    OutfittingGroupView,
    OutfittingItemView,
    OutfittingRootView,
    PowerplayRootView,
    RolePanelRootView,
    StationMenuRootView,
    UIRootSnapshot,
    _clean_ui_text,
)


_MISSION_BOARD_WAIT_TEXTS = frozenset({
    'stand by',
    '임무 게시판 불러오는 중',
    'mission board loading',
})


def is_mission_board_wait_snapshot(snapshot) -> bool:
    """Return True when a MissionBoardApp focus snapshot represents an active wait state."""
    if snapshot is None:
        return False
    if getattr(snapshot, 'is_wait_state', False) is True:
        return True
    texts = getattr(snapshot, 'texts', ()) or ()
    return any(
        isinstance(t, str) and t.strip().casefold() in _MISSION_BOARD_WAIT_TEXTS
        for t in texts
    )


def format_outfitting_header(view: OutfittingRootView, *, lang: str | None = None) -> str:
    """Format a concise screen-reader header summary in KO or EN."""
    is_ko = (lang or current_language()) == 'ko'
    parts: list[str] = []
    ship_name = _clean_ui_text(view.ship_name)
    if ship_name:
        parts.append(ship_name)
    if is_ko:
        parts.append(f'잔고 {view.credits_balance:,} 크레딧')
        if view.insurance_cost > 0:
            parts.append(f'보험료 {view.insurance_cost:,} 크레딧')
        if view.max_stored_modules > 0:
            parts.append(f'보관 모듈 {view.stored_modules_count}/{view.max_stored_modules}')
        if view.ship_is_hot:
            parts.append('수배 함선')
    else:
        parts.append(f'Balance {view.credits_balance:,} CR')
        if view.insurance_cost > 0:
            parts.append(f'Rebuy {view.insurance_cost:,} CR')
        if view.max_stored_modules > 0:
            parts.append(f'Stored modules {view.stored_modules_count}/{view.max_stored_modules}')
        if view.ship_is_hot:
            parts.append('Hot ship')
    return ', '.join(parts)


def format_outfitting_comparison(view: OutfittingRootView, *, max_stats: int = 3, lang: str | None = None) -> str:
    """Format before/after module comparison stat deltas concisely in KO or EN."""
    if not view.comparison_stats:
        return ''
    is_ko = (lang or current_language()) == 'ko'
    bits: list[str] = []
    for cs in view.comparison_stats:
        if len(bits) >= max_stats:
            break
        name = _clean_ui_text(cs.name)
        val = _clean_ui_text(cs.delta_text or cs.proposed_text)
        if not name or not val:
            continue
        tag = ''
        if cs.improved is True:
            tag = ' (향상)' if is_ko else ' (better)'
        elif cs.improved is False:
            tag = ' (감소)' if is_ko else ' (worse)'
        bits.append(f'{name} {val}{tag}')
    if not bits:
        return ''
    prefix = '비교' if is_ko else 'Compare'
    return f"{prefix}: {', '.join(bits)}"


def format_outfitting_group(group: OutfittingGroupView, *, lang: str | None = None) -> str:
    """Format an Outfitting category group with explicit semantic badge counts (no reversed unlabeled numbers)."""
    is_ko = (lang or current_language()) == 'ko'
    parts = [_clean_ui_text(group.label) or str(group.group_id)]
    if is_ko:
        if group.stored_count > 0:
            parts.append(f'보관 {group.stored_count}개')
        if group.credits_available_count > 0:
            parts.append(f'구매 가능 {group.credits_available_count}개')
        if group.arx_available_count > 0:
            parts.append(f'특수 장비 {group.arx_available_count}개')
        if not group.enabled:
            parts.append('비활성')
    else:
        if group.stored_count > 0:
            parts.append(f'{group.stored_count} stored')
        if group.credits_available_count > 0:
            parts.append(f'{group.credits_available_count} available')
        if group.arx_available_count > 0:
            parts.append(f'{group.arx_available_count} special')
        if not group.enabled:
            parts.append('disabled')
    return ', '.join(parts)


def format_outfitting_item(item: OutfittingItemView, *, lang: str | None = None) -> str:
    """Format an Outfitting shop/stored module cleanly with slot compatibility and price."""
    is_ko = (lang or current_language()) == 'ko'
    head = _clean_ui_text(item.name) or (f'모듈 {item.item_id}' if is_ko else f'Module {item.item_id}')
    if item.module_size > 0 and item.module_class:
        prefix = f'{item.module_size}{item.module_class}'
        if not head.casefold().startswith(f'{prefix} '.casefold()):
            head = f'{prefix} {head}'
    elif item.module_size > 0:
        sz_prefix = f'크기 {item.module_size}' if is_ko else f'Size {item.module_size}'
        if not head.casefold().startswith(f'{sz_prefix} '.casefold()):
            head = f'{sz_prefix} {head}'

    parts = [head]
    if is_ko:
        if item.is_equipped:
            parts.append('장착됨')
        elif item.is_stored:
            parts.append('보관 중')
        if not item.compatible:
            parts.append(_clean_ui_text(item.purchase_disallowed_reason) or '호환 슬롯 없음')
        elif item.available_slot_count > 0:
            parts.append(f'호환 슬롯 {item.available_slot_count}개')
        if item.base_price > 0:
            parts.append(f'{item.base_price:,} 크레딧')
        if item.is_modified:
            parts.append('엔지니어링됨')
        if item.is_hot:
            parts.append('수배 모듈')
    else:
        if item.is_equipped:
            parts.append('Equipped')
        elif item.is_stored:
            parts.append('Stored')
        if not item.compatible:
            parts.append(_clean_ui_text(item.purchase_disallowed_reason) or 'Incompatible slot')
        elif item.available_slot_count > 0:
            slot_lbl = 'compatible slot' if item.available_slot_count == 1 else 'compatible slots'
            parts.append(f'{item.available_slot_count} {slot_lbl}')
        if item.base_price > 0:
            parts.append(f'{item.base_price:,} CR')
        if item.is_modified:
            parts.append('Engineered')
        if item.is_hot:
            parts.append('Hot module')
    return ', '.join(parts)


def format_mission_depot(view: MissionBoardRootView) -> str:
    """The button of the Mission Depot as the game shows it, or nothing while the depot is empty."""
    return f'Mission Depot, {view.depot_available}' if view.depot_available > 0 else ''


def format_mission_board_summary(
    view: MissionBoardRootView, *, lang: str | None = None, with_depot: bool = True,
) -> str:
    """Format a concise Mission Board summary from direct-memory DataStore."""
    is_ko = (lang or current_language()) == 'ko'
    parts: list[str] = []
    missions_progress = _clean_ui_text(view.missions_progress)
    cargo_capacity = _clean_ui_text(view.cargo_capacity)
    jump_range_text = _clean_ui_text(view.jump_range_text)
    if missions_progress:
        parts.append(f'진행 임무 {missions_progress}' if is_ko else f'Active missions {missions_progress}')
    if view.complete_available > 0:
        parts.append(f'완료 가능 {view.complete_available}건' if is_ko else f'{view.complete_available} ready to complete')
    if with_depot and view.depot_available > 0:
        parts.append(f'화물 창고 {view.depot_available}건' if is_ko else f'Depot {view.depot_available}')
    if cargo_capacity:
        parts.append(f'화물칸 {cargo_capacity}' if is_ko else f'Cargo {cargo_capacity}')
    if jump_range_text:
        parts.append(f'점프 거리 {jump_range_text}' if is_ko else f'Jump range {jump_range_text}')
    avail_cats = [c for c in view.categories if c.current_available > 0]
    if avail_cats:
        cat_bits = [
            f'{title} {c.current_available}'
            for c in avail_cats[:4]
            if (title := _clean_ui_text(c.title))
        ]
        if cat_bits:
            prefix = '수락 가능' if is_ko else 'Available'
            parts.append(f"{prefix}: {', '.join(cat_bits)}")
    return ', '.join(parts)


def format_mission_detail_summary(detail: MissionDetailView, *, lang: str | None = None) -> str:
    """Format Depth 3-5 MissionInformation objectives & rewards concisely in KO or EN."""
    is_ko = (lang or current_language()) == 'ko'
    parts: list[str] = []
    objectives = [o for raw_o in detail.objectives[:2] if (o := _clean_ui_text(raw_o))]
    if objectives:
        obj_txt = ' / '.join(objectives)
        parts.append(f'목표: {obj_txt}' if is_ko else f'Objectives: {obj_txt}')
    if detail.rewards:
        rew_bits = [
            txt for r in detail.rewards[:3]
            if (txt := _clean_ui_text(r.label or r.amount_text))
        ]
        if rew_bits:
            parts.append((f"보상: {', '.join(rew_bits)}") if is_ko else (f"Rewards: {', '.join(rew_bits)}"))
    req_txt = _clean_ui_text(detail.requirements_text)
    if req_txt:
        parts.append(f'요구 조건: {req_txt}' if is_ko else f'Requirements: {req_txt}')
    return ', '.join(parts)


def format_station_menu_summary(view: StationMenuRootView, *, lang: str | None = None) -> str:
    is_ko = (lang or current_language()) == 'ko'
    parts: list[str] = []
    for raw_field in (view.station_name, view.faction_name, view.status_text):
        cleaned = _clean_ui_text(raw_field)
        if cleaned:
            parts.append(cleaned)
    if view.services_available:
        parts.append(
            f'이용 가능 서비스 {len(view.services_available)}개'
            if is_ko else f'{len(view.services_available)} services available'
        )
    return ', '.join(parts)


def format_external_panel_summary(view: ExternalPanelRootView, *, lang: str | None = None) -> str:
    is_ko = (lang or current_language()) == 'ko'
    parts: list[str] = []
    if view.active_mission_count > 0:
        parts.append(
            f'진행 임무 {view.active_mission_count}건' if is_ko else f'{view.active_mission_count} active missions'
        )
    objs = [o for raw_o in view.selected_objectives[:2] if (o := _clean_ui_text(raw_o))]
    if objs:
        obj_txt = ' / '.join(objs)
        parts.append(f'목표: {obj_txt}' if is_ko else f'Objective: {obj_txt}')
    rews = [r for raw_r in view.selected_rewards[:2] if (r := _clean_ui_text(raw_r))]
    if rews:
        parts.append((f"보상: {', '.join(rews)}") if is_ko else (f"Rewards: {', '.join(rews)}"))
    voucher = _clean_ui_text(view.voucher_summary)
    if voucher:
        parts.append(voucher)
    return ', '.join(parts)


def _format_map_ui_summary_parts(view: MapUIRootView, *, lang: str | None = None) -> list[str]:
    is_ko = (lang or current_language()) == 'ko'
    parts: list[str] = []
    body_nm = _clean_ui_text(view.selected_body_name)
    sys_nm = _clean_ui_text(view.selected_system_name)
    if body_nm:
        parts.append(body_nm)
    elif sys_nm:
        parts.append(sys_nm)
    route_dest = _clean_ui_text(view.route_destination)
    if route_dest and view.route_jumps is not None:
        parts.append(
            f'항로 {route_dest} ({view.route_jumps}회 도약)'
            if is_ko else f'Route {route_dest} ({view.route_jumps} jumps)'
        )
    if view.political_details:
        for item in view.political_details[:4]:
            c = _clean_ui_text(item)
            if c:
                parts.append(c)
    else:
        pol = _clean_ui_text(view.political_summary)
        if pol:
            parts.append(pol)
    if view.astronomical_details:
        for item in view.astronomical_details[:4]:
            c = _clean_ui_text(item)
            if c:
                parts.append(c)
    else:
        astro = _clean_ui_text(view.astronomical_summary)
        if astro:
            parts.append(astro)
    if view.missions_count > 0:
        parts.append(f'임무 {view.missions_count}건' if is_ko else f'{view.missions_count} missions')
    if view.stored_ships_count > 0:
        parts.append(f'보관 함선 {view.stored_ships_count}척' if is_ko else f'{view.stored_ships_count} stored ships')
    return parts


def format_map_ui_summary(view: MapUIRootView, *, lang: str | None = None) -> str:
    return ', '.join(_format_map_ui_summary_parts(view, lang=lang))


def format_map_powerplay_lines(
    view: MapUIRootView,
    *,
    lang: str | None = None,
    brief: bool = False,
) -> tuple[str, ...]:
    """Format labeled Powerplay lines for a selected map system (never bare numbers)."""
    is_ko = (lang or current_language()) == 'ko'
    pp = view.powerplay_info
    if pp is not None:
        if brief:
            pname = _clean_ui_text(pp.power_name)
            sname = _clean_ui_text(pp.state_name)
            if pname and sname:
                return ((f'파워플레이: {pname}, {sname}',) if is_ko else (f'Powerplay: {pname}, {sname}',))
            if pname:
                return ((f'파워플레이: {pname}',) if is_ko else (f'Powerplay: {pname}',))
            if sname:
                return ((f'파워플레이 상태: {sname}',) if is_ko else (f'Powerplay State: {sname}',))
            return ()
        out: list[str] = []
        seen: set[str] = set()

        def _push(raw: str | None) -> None:
            c = _clean_ui_text(raw or '')
            if c and c.casefold() not in seen:
                seen.add(c.casefold())
                out.append(c)

        if pp.power_name:
            _push(f'지배 세력: {pp.power_name}' if is_ko else f'Controlling Power: {pp.power_name}')
        if pp.state_name:
            _push(f'파워플레이 상태: {pp.state_name}' if is_ko else f'Powerplay State: {pp.state_name}')
        if pp.opposing_power_name:
            _push(f'경쟁 세력: {pp.opposing_power_name}' if is_ko else f'Opposing Power: {pp.opposing_power_name}')
        if pp.control_points is not None and (pp.power_name or pp.control_points > 0):
            _push(f'통제 점수: {pp.control_points:,}' if is_ko else f'Control Points: {pp.control_points:,}')
        if pp.opposing_control_points is not None and (pp.opposing_power_name or pp.opposing_control_points > 0):
            _push(
                f'경쟁 통제 점수: {pp.opposing_control_points:,}'
                if is_ko else f'Opposing Control Points: {pp.opposing_control_points:,}'
            )
        if pp.fortification_value is not None and pp.fortification_value > 0:
            _push(f'강화 점수: {pp.fortification_value:,}' if is_ko else f'Fortification: {pp.fortification_value:,}')
        if pp.undermining_value is not None and pp.undermining_value > 0:
            _push(f'약화 점수: {pp.undermining_value:,}' if is_ko else f'Undermining: {pp.undermining_value:,}')
        if pp.territory_defence:
            _push(f'영역 방어: {pp.territory_defence}' if is_ko else f'Territory Defence: {pp.territory_defence}')
        if pp.frontline_defence:
            _push(f'전선 방어: {pp.frontline_defence}' if is_ko else f'Frontline Defence: {pp.frontline_defence}')
        if pp.state_description:
            _push(pp.state_description)
        if pp.last_update_label:
            _push(pp.last_update_label)
        return tuple(out)
    if view.powerplay_details:
        return view.powerplay_details
    if view.powerplay_summary:
        cleaned = _clean_ui_text(view.powerplay_summary)
        return (cleaned,) if cleaned else ()
    return ()


def format_map_ui_detail_lines(
    view: MapUIRootView,
    *,
    lang: str | None = None,
    include_powerplay: bool = True,
) -> tuple[str, ...]:
    """Return ordered, deduplicated player-facing detail lines for a selected map system/body."""
    is_ko = (lang or current_language()) == 'ko'
    lines: list[str] = []
    seen: set[str] = set()

    def _add(raw: str | None) -> None:
        c = _clean_ui_text(raw or '')
        if not c:
            return
        k = c.casefold()
        if k not in seen:
            seen.add(k)
            lines.append(c)

    def _add_section(details: tuple[str, ...], summary: str) -> None:
        if details:
            for item in details:
                _add(item)
        elif summary:
            for part in summary.split(', '):
                _add(part)

    _add(view.selected_body_name or view.selected_system_name)
    dist_clean = _clean_ui_text(view.distance_label)
    if dist_clean:
        dist_val = dist_clean.split(':', 1)[1].strip() if ':' in dist_clean else dist_clean
        astro_has_dist = any(
            dist_val.casefold() in _clean_ui_text(item).casefold()
            for item in view.astronomical_details
        )
        if not astro_has_dist:
            if ':' in dist_clean:
                _add(dist_clean)
            else:
                _add(f'거리: {dist_clean}' if is_ko else f'Distance: {dist_clean}')
    _add(view.description)
    route_dest = _clean_ui_text(view.route_destination)
    if route_dest and view.route_jumps is not None:
        _add(
            f'항로 {route_dest} ({view.route_jumps}회 도약)'
            if is_ko else f'Route {route_dest} ({view.route_jumps} jumps)'
        )
    _add_section(view.astronomical_details, view.astronomical_summary)
    _add_section(view.political_details, view.political_summary)
    if include_powerplay:
        for pp_line in format_map_powerplay_lines(view, lang=lang, brief=True):
            _add(pp_line)
    if view.missions_count > 0:
        _add(f'임무 {view.missions_count}건' if is_ko else f'{view.missions_count} missions')
    if view.stored_ships_count > 0:
        _add(f'보관 함선 {view.stored_ships_count}척' if is_ko else f'{view.stored_ships_count} stored ships')
    return tuple(lines)


_MAP_UNAVAILABLE_MARKERS = (
    'system data unavailable',
    'data unavailable',
    '데이터 없음',
    '사용할 수 없음',
)
_MAP_SYSTEM_HEADINGS = (
    'system information',
    'astronomical information',
    'body information',
    'system summary',
)


def _text_matches_map_name(text_cf: str, name_cf: str) -> bool:
    if text_cf == name_cf:
        return True
    return re.search(rf'(?<!\w){re.escape(name_cf)}(?!\w)', text_cf) is not None


def map_ui_panel_match_mode(focus_snapshot: object, view: MapUIRootView) -> str | None:
    """Return ``'system'``, ``'powerplay'``, or ``None`` for a MapUIApp right subpanel."""
    raw_texts = getattr(focus_snapshot, 'texts', ()) or ()
    texts_cf = [
        cleaned.casefold()
        for t in raw_texts
        if isinstance(t, str) and (cleaned := t.strip())
    ]
    if not texts_cf:
        return None
    if any(marker in lc for lc in texts_cf for marker in _MAP_UNAVAILABLE_MARKERS):
        return None
    sel_names = [
        n.strip().casefold()
        for n in (view.selected_system_name, view.selected_body_name)
        if isinstance(n, str) and n.strip()
    ]
    has_sys_info = any('system information' in lc for lc in texts_cf)
    if any('powerplay' in lc for lc in texts_cf) and not has_sys_info:
        if not (view.powerplay_info is not None or view.powerplay_details or view.powerplay_summary):
            return None
        if sel_names and not any(_text_matches_map_name(lc, sn) for sn in sel_names for lc in texts_cf):
            return None
        return 'powerplay'
    if not any(hd in lc for hd in _MAP_SYSTEM_HEADINGS for lc in texts_cf):
        return None
    if sel_names:
        return 'system' if any(_text_matches_map_name(lc, sn) for sn in sel_names for lc in texts_cf) else None
    return 'system'


def format_role_panel_summary(view: RolePanelRootView, *, lang: str | None = None) -> str:
    """Format a concise Role Panel ship/suit/crew summary from direct-memory DataStore."""
    is_ko = (lang or current_language()) == 'ko'
    parts: list[str] = []
    ship_model = _clean_ui_text(view.ship_model)
    if ship_model:
        parts.append(ship_model)
    if view.hull_pct is not None:
        parts.append(f'선체 {view.hull_pct}%' if is_ko else f'Hull {view.hull_pct}%')
    if view.shield_pct is not None:
        parts.append(f'실드 {view.shield_pct}%' if is_ko else f'Shield {view.shield_pct}%')
    suit_name = _clean_ui_text(view.suit_name)
    if suit_name:
        parts.append(f'슈트 {suit_name}' if is_ko else f'Suit {suit_name}')
    if view.crew_count > 0:
        parts.append(f'승무원 {view.crew_count}명' if is_ko else f'Crew {view.crew_count}')
    if view.has_srv:
        parts.append('SRV 탑재' if is_ko else 'SRV equipped')
    if view.has_fighter:
        parts.append('전투기 탑재' if is_ko else 'Fighter equipped')
    return ', '.join(parts)


def format_powerplay_summary(view: PowerplayRootView, *, lang: str | None = None) -> str:
    is_ko = (lang or current_language()) == 'ko'
    parts: list[str] = []
    player_power = _clean_ui_text(view.player_power)
    player_rank = _clean_ui_text(view.player_rank)
    player_merits = _clean_ui_text(view.player_merits)
    if player_power:
        parts.append(f'소속 세력 {player_power}' if is_ko else f'Pledged to {player_power}')
    if player_rank:
        parts.append(f'등급 {player_rank}' if is_ko else f'Rank {player_rank}')
    if player_merits:
        parts.append(f'공적 {player_merits}' if is_ko else f'Merits {player_merits}')
    if view.assignments_count > 0:
        parts.append(f'할당 과제 {view.assignments_count}건' if is_ko else f'{view.assignments_count} assignments')
    if not parts and view.power_count > 0:
        parts.append(f'파워플레이 세력 {view.power_count}개' if is_ko else f'{view.power_count} Powerplay powers')
    return ', '.join(parts)


def format_ui_root_context_summary(
    snapshot: UIRootSnapshot,
    *,
    active_root_class: str | None = None,
    lang: str | None = None,
) -> str | None:
    """Centralized formatter returning the most relevant live UI context summary."""
    if active_root_class == 'Outfitting3App' and snapshot.outfitting is not None:
        return format_outfitting_header(snapshot.outfitting, lang=lang)
    if active_root_class == 'MissionBoardApp' and snapshot.mission_board is not None:
        return format_mission_board_summary(snapshot.mission_board, lang=lang)
    if active_root_class == 'StationMenu2App' and snapshot.station_menu is not None:
        return format_station_menu_summary(snapshot.station_menu, lang=lang)
    if active_root_class == 'CockpitExternalPanelApp' and snapshot.external_panel is not None:
        return format_external_panel_summary(snapshot.external_panel, lang=lang)
    if active_root_class == 'MapUIApp' and snapshot.map_ui is not None:
        return format_map_ui_summary(snapshot.map_ui, lang=lang)
    if active_root_class in ('PowerplayPledgeApp', 'StationContactApp') and snapshot.powerplay is not None:
        return format_powerplay_summary(snapshot.powerplay, lang=lang)
    gui_focus = snapshot.status.gui_focus if snapshot.status is not None else None
    if (active_root_class in ('CockpitRolePanelApp', 'RolePanel3App') or gui_focus == 4) and snapshot.role_panel is not None:
        return format_role_panel_summary(snapshot.role_panel, lang=lang)
    if snapshot.outfitting is not None:
        return format_outfitting_header(snapshot.outfitting, lang=lang)
    if snapshot.station_menu is not None:
        return format_station_menu_summary(snapshot.station_menu, lang=lang)
    if snapshot.role_panel is not None:
        return format_role_panel_summary(snapshot.role_panel, lang=lang)
    if snapshot.mission_board is not None:
        return format_mission_board_summary(snapshot.mission_board, lang=lang)
    if snapshot.map_ui is not None:
        return format_map_ui_summary(snapshot.map_ui, lang=lang)
    if snapshot.powerplay is not None:
        return format_powerplay_summary(snapshot.powerplay, lang=lang)
    return None


def enrich_focus_text_from_ui_root(
    focus_snapshot: Any,
    ui_root: UIRootSnapshot | None,
    base_text: str,
    *,
    prev_obs: Any = None,
    lang: str | None = None,
) -> str:
    """Enrich O(1) Scaleform focus speech with verified Depth 2-5 native UIRootHub details.

    Never duplicates phrases already present in ``base_text`` and keeps arrowing concise.
    """
    if not base_text or ui_root is None or focus_snapshot is None:
        return base_text
    root_cls = getattr(focus_snapshot, 'root_class', None) or ''
    prev_root = getattr(prev_obs, 'root_class', None) if prev_obs is not None else None
    entered_screen = bool(root_cls and root_cls != prev_root)
    base_cf = base_text.casefold()
    lead = ''
    extras: list[str] = []

    def _add_unique(chunk: str) -> None:
        c = _clean_ui_text(chunk)
        if not c:
            return
        if c.casefold() in base_cf or any(c.casefold() in e.casefold() for e in extras):
            return
        extras.append(c)

    if root_cls == 'Outfitting3App' and ui_root.outfitting is not None:
        # Resolve exact installed module name for ItemSlot focus when Scaleform's itemDetails
        # panel was hidden (e.g. disabled/incompatible Class 1 slots during Equip-module mode).
        ctl_cls = (getattr(focus_snapshot, 'control_class', None) or '').casefold()
        snap_slot_id = getattr(focus_snapshot, 'slot_id', None)
        if ctl_cls.rsplit('::', 1)[-1] == 'itemslot' and snap_slot_id is not None and ui_root.outfitting.item_slots:
            sid_str = str(snap_slot_id)
            matched_slot = next((s for s in ui_root.outfitting.item_slots if s.slot_id == sid_str), None)
            if matched_slot is not None and not matched_slot.is_empty:
                mod_disp = _clean_ui_text(matched_slot.module_display)
                if mod_disp:
                    is_ko = (lang or current_language()) == 'ko'
                    placeholder = '점유됨' if is_ko else 'Occupied'
                    if placeholder in base_text:
                        repl = (f'현재 {mod_disp}' if is_ko else f'Current {mod_disp}')
                        base_text = base_text.replace(placeholder, repl, 1)
                        base_cf = base_text.casefold()
        if entered_screen:
            _add_unique(format_outfitting_header(ui_root.outfitting, lang=lang))
        comp = format_outfitting_comparison(ui_root.outfitting, max_stats=3, lang=lang)
        if comp:
            _add_unique(comp)
    elif root_cls == 'MissionBoardApp' and ui_root.mission_board is not None:
        # Render-vs-State Boundary (#137): Scaleform renders localized mission briefings,
        # objectives, and reward option buttons directly. Only enrich structured Mission Board
        # header counts on screen entry or after empty-category hydration — never overlay raw
        # DataStore mission detail/reward sentence templates onto focused controls.
        mb = ui_root.mission_board
        ctl_cls = (getattr(focus_snapshot, 'control_class', None) or '').casefold()
        cur_is_wait = is_mission_board_wait_snapshot(focus_snapshot)
        if entered_screen:
            if not cur_is_wait:
                # Goods to hand in are easy to miss in the middle of the line, so the depot comes first.
                lead = format_mission_depot(mb)
                _add_unique(format_mission_board_summary(mb, lang=lang, with_depot=False))
        elif (prev_obs is not None
              and getattr(prev_obs, 'root_class', None) == 'MissionBoardApp'
              and 'missioncategorybutton' in ctl_cls):
            prev_texts = [t.strip() for t in (getattr(prev_obs, 'texts', ()) or ()) if isinstance(t, str) and t.strip()]
            cur_texts = [t.strip() for t in (getattr(focus_snapshot, 'texts', ()) or ()) if isinstance(t, str) and t.strip()]
            cur_is_zero = ('0' in cur_texts[1:] and '/0' in cur_texts[1:])
            prev_is_wait = is_mission_board_wait_snapshot(prev_obs)
            if cur_texts and not cur_is_zero and not cur_is_wait and (
                prev_is_wait
                or (prev_texts
                    and prev_texts[0].casefold() == cur_texts[0].casefold()
                    and '0' in prev_texts[1:] and '/0' in prev_texts[1:])
            ):
                # Goods to hand in are easy to miss in the middle of the line, so the depot comes first.
                lead = format_mission_depot(mb)
                _add_unique(format_mission_board_summary(mb, lang=lang, with_depot=False))
    elif root_cls == 'StationMenu2App' and ui_root.station_menu is not None:
        if entered_screen:
            _add_unique(format_station_menu_summary(ui_root.station_menu, lang=lang))
    elif root_cls == 'CockpitExternalPanelApp' and ui_root.external_panel is not None:
        # Render-vs-State Boundary (#137): Scaleform renders active Transactions mission details
        # natively; do not overlay untranslated DataStore objective/reward templates onto focus.
        pass
    elif root_cls == 'MapUIApp' and ui_root.map_ui is not None:
        ctl_nm = getattr(focus_snapshot, 'control_name', None) or ''
        meta = getattr(focus_snapshot, 'map_focus_meta', None)
        zone = meta.get('zone') if isinstance(meta, dict) else None
        subzone = meta.get('subzone') if isinstance(meta, dict) else None
        if ctl_nm == 'map_selection' or entered_screen:
            for part in _format_map_ui_summary_parts(ui_root.map_ui, lang=lang):
                _add_unique(part)
        elif zone == 'right_panel' and subzone == 'right_subpanel':
            mode = map_ui_panel_match_mode(focus_snapshot, ui_root.map_ui)
            if mode == 'system':
                for part in _format_map_ui_summary_parts(ui_root.map_ui, lang=lang):
                    _add_unique(part)
            elif mode == 'powerplay':
                for item in format_map_powerplay_lines(ui_root.map_ui, lang=lang, brief=False)[:3]:
                    _add_unique(item)
    elif root_cls in ('RolePanel3App', 'CockpitRolePanelApp') and ui_root.role_panel is not None:
        if entered_screen:
            _add_unique(format_role_panel_summary(ui_root.role_panel, lang=lang))
    elif root_cls == 'PowerplayPledgeApp' and ui_root.powerplay is not None:
        if entered_screen:
            _add_unique(format_powerplay_summary(ui_root.powerplay, lang=lang))
    elif root_cls == 'CodexApp' and ui_root.codex is not None:
        if ui_root.codex.article_title and entered_screen:
            _add_unique(ui_root.codex.article_title)

    if lead:
        base_text = f'{lead}. {base_text}'
    if not extras:
        return base_text
    return f"{base_text}. {', '.join(extras)}"
