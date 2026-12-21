"""Pure parsers turning live DataStore subtrees and ShipState snapshots into DataFlowHub views."""
from __future__ import annotations

import math
import re
from typing import Any

from .models import (
    CargoItemView,
    CommanderView,
    CommsNotificationsView,
    GameSessionView,
    InventoryModulesView,
    LocationRouteView,
    MissionItemView,
    MissionsView,
    ModuleItemView,
    RouteHop,
)

from native.frontier_tokens import clean_frontier_text

_TOKEN_VALUE_RE = re.compile(r'#value=([-+]?\d+(?:\.\d+)?)')


def parse_token_int(raw: Any) -> int | None:
    """Extract an integer from either a plain number or a Frontier ``$PRICE:#value=790702;`` token."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and math.isfinite(raw):
        return int(round(raw))
    if not isinstance(raw, str):
        return None
    txt = raw.strip()
    if not txt:
        return None
    m = _TOKEN_VALUE_RE.search(txt)
    if m:
        try:
            return int(round(float(m.group(1))))
        except ValueError:
            return None
    cleaned = txt.replace(',', '').replace('Cr', '').replace('CR', '').strip()
    try:
        return int(round(float(cleaned)))
    except ValueError:
        return None


def parse_clean_text(raw: Any) -> str:
    """Return human-readable text with unresolved raw Frontier localization tokens stripped."""
    if not isinstance(raw, str):
        return ''
    return clean_frontier_text(raw)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_items(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return list(value.values())
    return []


def parse_game_session_view(game_state: Any) -> GameSessionView:
    gs = _as_dict(game_state)
    return GameSessionView(
        is_online=bool(gs.get('isOnline', False)),
        is_supercruise=bool(gs.get('isSupercruise', False)),
        is_hyperspace=bool(gs.get('isHyperspace', False)),
        is_charging_fsd=bool(gs.get('isChargingFSD', False)),
        is_fss=bool(gs.get('isFSS', False)),
        is_srv=bool(gs.get('isSRV', False)),
        is_fighter=bool(gs.get('isFighter', False)),
        is_shuttle=bool(gs.get('isShuttle', False)),
        is_multicrew=bool(gs.get('isMulticrew', False)),
        is_training=bool(gs.get('isTraining', False)),
        is_tutorial_flow=bool(gs.get('isTutorialFlow', False)),
        is_cqc=bool(gs.get('isCQC', False) or gs.get('isCQCArena', False)),
        has_carrier_access=bool(gs.get('hasCarrierAccess', False)),
        is_carrier_owner=bool(gs.get('isCarrierOwner', False)),
        platform=parse_clean_text(gs.get('platform', '')),
    )


def parse_commander_view(
    player_data: Any,
    commander_menu: Any,
    *,
    status_snapshot: Any = None,
    entity_ctx: Any = None,
    prev: CommanderView | None = None,
) -> CommanderView:
    pd = _as_dict(player_data)
    cm = _as_dict(commander_menu)
    name = (
        parse_clean_text(pd.get('commanderName'))
        or parse_clean_text(cm.get('commanderName'))
        or parse_clean_text(getattr(entity_ctx, 'commander_name', ''))
        or (prev.commander_name if prev is not None else '')
    )
    credits_val = None
    if status_snapshot is not None:
        raw_bal = getattr(status_snapshot, 'balance', None)
        if type(raw_bal) is int and raw_bal >= 0:
            credits_val = raw_bal
    if credits_val is None:
        credits_val = parse_token_int(pd.get('balanceStr'))
    if credits_val is None:
        credits_val = parse_token_int(cm.get('commanderCredits'))
    if credits_val is None and prev is not None:
        credits_val = prev.credits

    arx_val = parse_token_int(pd.get('arxValue'))
    if arx_val is None:
        arx_val = parse_token_int(cm.get('frontierCredits'))
    if arx_val is None and prev is not None:
        arx_val = prev.arx

    merits_val = parse_token_int(pd.get('totalMerits'))
    if merits_val is None and prev is not None:
        merits_val = prev.merits

    legal = getattr(status_snapshot, 'legal_state', None) if status_snapshot is not None else None
    if legal is None and prev is not None:
        legal = prev.legal_state

    avatar = (
        parse_clean_text(pd.get('avatarIcon'))
        or parse_clean_text(cm.get('avatarUrl'))
        or (prev.avatar_icon if prev is not None else '')
    )
    return CommanderView(
        commander_name=name,
        credits=credits_val,
        arx=arx_val,
        merits=merits_val,
        legal_state=legal,
        avatar_icon=avatar,
    )


def parse_location_route_view(
    galaxy_map: Any,
    starport_menu: Any,
    *,
    ship_snapshot: Any = None,
    status_snapshot: Any = None,
    entity_ctx: Any = None,
    native_route_hops: tuple[RouteHop, ...] | None = None,
    prev: LocationRouteView | None = None,
) -> LocationRouteView:
    gm = _as_dict(galaxy_map)
    sm = _as_dict(starport_menu)
    nav_t = getattr(ship_snapshot, 'nav_target', None) if ship_snapshot is not None else None

    dest_name = parse_clean_text(getattr(nav_t, 'target_name', '')) if nav_t is not None else ''
    dest_sys = parse_clean_text(getattr(nav_t, 'target_system', '')) if nav_t is not None else ''
    raw_body_id = getattr(nav_t, 'body_address', None) if nav_t is not None else None
    dest_body_id = int(raw_body_id) if type(raw_body_id) is int and raw_body_id > 0 else None

    is_docked: bool | None = None
    if status_snapshot is not None:
        raw_flags = getattr(status_snapshot, 'flags', None)
        if type(raw_flags) is int:
            is_docked = bool(raw_flags & 1)

    header = _as_dict(sm.get('header'))
    in_station_ctx = (is_docked is True) or (is_docked is None and bool(sm))
    if in_station_ctx:
        station_name = (
            parse_clean_text(getattr(entity_ctx, 'station_name', ''))
            or parse_clean_text(header.get('stationName') or header.get('title') or header.get('name'))
            or parse_clean_text(sm.get('stationName'))
            or (prev.station_name if prev is not None else '')
        )
        station_type = (
            parse_clean_text(getattr(entity_ctx, 'station_type', ''))
            or parse_clean_text(sm.get('locationType'))
            or (prev.station_type if prev is not None else '')
        )
        station_faction = (
            parse_clean_text(getattr(entity_ctx, 'station_faction', ''))
            or (prev.station_faction if prev is not None else '')
        )
        station_government = (
            parse_clean_text(getattr(entity_ctx, 'station_government', ''))
            or (prev.station_government if prev is not None else '')
        )
        station_economy = (
            parse_clean_text(getattr(entity_ctx, 'station_economy', ''))
            or (prev.station_economy if prev is not None else '')
        )
        raw_mid = getattr(entity_ctx, 'station_market_id', None) if entity_ctx is not None else None
        station_market_id = (
            raw_mid
            if type(raw_mid) is int and raw_mid > 0
            else (prev.station_market_id if prev is not None else None)
        )
    else:
        station_name = ''
        station_type = ''
        station_faction = ''
        station_government = ''
        station_economy = ''
        station_market_id = None

    star_system = (
        parse_clean_text(getattr(entity_ctx, 'star_system', ''))
        or parse_clean_text(header.get('starSystem') or header.get('systemName'))
        or parse_clean_text(_as_dict(gm.get('currentMarker')).get('name'))
        or (prev.star_system if prev is not None else '')
    )
    same_system_as_prev = (
        prev is not None
        and bool(prev.star_system)
        and (not star_system or star_system == prev.star_system)
    )
    body_name = (
        parse_clean_text(header.get('bodyName'))
        or (prev.body_name if same_system_as_prev else '')
    )

    hops: list[RouteHop] = []
    rt = gm.get('RouteTracker')
    raw_hops: list[Any] | tuple[Any, ...] = ()
    if isinstance(rt, (list, tuple)):
        raw_hops = rt
    elif isinstance(rt, dict):
        for key in ('hops', 'route', 'systems'):
            cand = rt.get(key)
            if isinstance(cand, (list, tuple)):
                raw_hops = cand
                break
    for entry in raw_hops:
        if isinstance(entry, str):
            nm = parse_clean_text(entry)
            if nm:
                hops.append(RouteHop(star_system=nm))
        elif isinstance(entry, dict):
            nm = parse_clean_text(entry.get('StarSystem') or entry.get('systemName') or entry.get('name'))
            if not nm:
                continue
            scls = parse_clean_text(entry.get('StarClass') or entry.get('starClass') or '')
            raw_d = entry.get('Distance') or entry.get('distanceLy') or entry.get('distance')
            dist_ly = float(raw_d) if isinstance(raw_d, (int, float)) and not isinstance(raw_d, bool) and math.isfinite(raw_d) else None
            hops.append(RouteHop(star_system=nm, star_class=scls, distance_ly=dist_ly))

    if native_route_hops is not None:
        # 1-hop PlayerRouteManager RAM is authoritative (including empty route on NavRouteClear).
        route_hops = native_route_hops
    else:
        route_hops = tuple(hops) if hops else (prev.route_hops if prev is not None and gm == {} else ())
    rem_jumps = max(0, len(route_hops) - 1)
    return LocationRouteView(
        star_system=star_system,
        body_name=body_name,
        station_name=station_name,
        station_type=station_type,
        station_faction=station_faction,
        station_government=station_government,
        station_economy=station_economy,
        station_market_id=station_market_id,
        destination_name=dest_name,
        destination_system=dest_sys,
        destination_body_id=dest_body_id,
        route_hops=route_hops,
        route_remaining_jumps=rem_jumps,
    )


def parse_inventory_modules_view(
    player_data: Any,
    spaceship: Any,
    commander_menu: Any,
    *,
    ship_snapshot: Any = None,
    status_snapshot: Any = None,
    entity_ctx: Any = None,
    native_modules: tuple[ModuleItemView, ...] | None = None,
    native_cargo_items: tuple[CargoItemView, ...] | None = None,
    prev: InventoryModulesView | None = None,
) -> InventoryModulesView:
    pd = _as_dict(player_data)
    sp = _as_dict(spaceship)
    cm = _as_dict(commander_menu)

    cargo_items: list[CargoItemView] = []
    raw_comm = pd.get('CommodityList')
    for entry in _as_items(raw_comm):
        if not isinstance(entry, dict):
            continue
        cnt = parse_token_int(entry.get('count') or entry.get('Count') or entry.get('quantity') or entry.get('amount'))
        if cnt is None or cnt <= 0:
            continue
        raw_name = parse_clean_text(entry.get('name') or entry.get('Name') or entry.get('symbol'))
        loc_name = parse_clean_text(entry.get('localisedName') or entry.get('Name_Localised') or entry.get('title'))
        if not raw_name and not loc_name:
            continue
        stolen = parse_token_int(entry.get('stolen') or entry.get('Stolen')) or 0
        cargo_items.append(CargoItemView(
            name=raw_name or loc_name,
            localised_name=loc_name or raw_name,
            count=cnt,
            stolen=max(0, stolen),
        ))

    ship_cargo = getattr(ship_snapshot, 'cargo', None) if ship_snapshot is not None else None
    cargo_used = 0
    cargo_cap = prev.cargo_capacity if prev is not None else None
    cargo_mass = 0.0
    if ship_cargo is not None:
        cargo_used = max(0, int(getattr(ship_cargo, 'used', 0) or 0))
        raw_cap = getattr(ship_cargo, 'capacity', None)
        if type(raw_cap) is int and raw_cap >= 0:
            cargo_cap = raw_cap
        raw_mass = getattr(ship_cargo, 'mass_tonnes', 0.0)
        if isinstance(raw_mass, (int, float)) and not isinstance(raw_mass, bool) and math.isfinite(raw_mass):
            cargo_mass = max(0.0, float(raw_mass))
    elif status_snapshot is not None:
        raw_c = getattr(status_snapshot, 'cargo', 0.0)
        if isinstance(raw_c, (int, float)) and not isinstance(raw_c, bool) and math.isfinite(raw_c):
            cargo_used = max(0, int(round(raw_c)))
            cargo_mass = max(0.0, float(raw_c))
    if cargo_used == 0 and cargo_items:
        cargo_used = sum(i.count for i in cargo_items)

    modules: list[ModuleItemView] = []
    raw_mods = sp.get('Modules')
    for slot_key, entry in (raw_mods.items() if isinstance(raw_mods, dict) else enumerate(_as_items(raw_mods))):
        if not isinstance(entry, dict):
            continue
        slot = parse_clean_text(entry.get('slot') or entry.get('Slot') or str(slot_key))
        item = parse_clean_text(entry.get('item') or entry.get('Item') or entry.get('name'))
        loc = parse_clean_text(entry.get('localisedName') or entry.get('title') or entry.get('displayName'))
        if not item and not loc:
            continue
        raw_h = entry['health'] if entry.get('health') is not None else entry.get('Health')
        h_pct = None
        if isinstance(raw_h, (int, float)) and not isinstance(raw_h, bool) and math.isfinite(raw_h):
            h_pct = float(raw_h) * 100.0 if 0.0 <= float(raw_h) <= 1.0 else float(raw_h)
        raw_p = entry['power'] if entry.get('power') is not None else entry.get('Power')
        pwr = float(raw_p) if isinstance(raw_p, (int, float)) and not isinstance(raw_p, bool) and math.isfinite(raw_p) else None
        raw_prio = entry['priority'] if entry.get('priority') is not None else entry.get('Priority')
        prio = parse_token_int(raw_prio)
        is_on = bool(entry.get('on', entry.get('On', True)))
        modules.append(ModuleItemView(
            slot=slot,
            item=item or loc,
            localised_name=loc or item,
            health_pct=h_pct,
            power=pwr,
            priority=prio,
            on=is_on,
        ))

    if native_cargo_items is not None:
        kept_items = tuple(native_cargo_items)
    elif cargo_items:
        kept_items = tuple(cargo_items)
    elif prev is not None and raw_comm is None:
        kept_items = prev.cargo_items
    else:
        kept_items = ()

    if native_modules is not None:
        kept_mods = tuple(native_modules)
    elif modules:
        kept_mods = tuple(modules)
    elif prev is not None and raw_mods is None:
        kept_mods = prev.modules
    else:
        kept_mods = ()
    if cargo_used == 0 and kept_items:
        cargo_used = sum(i.count for i in kept_items)
    ship_st = _as_dict(cm.get('shipStatus'))
    ship_id_view = getattr(ship_snapshot, 'identity', None) if ship_snapshot is not None else None
    ship_type = (
        parse_clean_text(getattr(ship_id_view, 'ship_type', ''))
        or parse_clean_text(getattr(entity_ctx, 'ship_type', ''))
        or parse_clean_text(ship_st.get('shipType') or ship_st.get('type'))
        or (prev.ship_type if prev is not None else '')
    )
    ship_name = (
        parse_clean_text(getattr(ship_id_view, 'ship_name', ''))
        or parse_clean_text(ship_st.get('shipName') or ship_st.get('name'))
        or (prev.ship_name if prev is not None else '')
    )
    ship_ident = (
        parse_clean_text(getattr(ship_id_view, 'ship_ident', ''))
        or (prev.ship_ident if prev is not None else '')
    )

    return InventoryModulesView(
        cargo_items=kept_items,
        cargo_used=cargo_used,
        cargo_capacity=cargo_cap,
        cargo_mass_t=cargo_mass,
        modules=kept_mods,
        ship_type=ship_type,
        ship_name=ship_name,
        ship_ident=ship_ident,
    )


def parse_missions_view(
    mission_board: Any,
    *,
    native_active: tuple[MissionItemView, ...] | None = None,
    prev: MissionsView | None = None,
) -> MissionsView:
    mb = _as_dict(mission_board)
    if not mb and native_active is None and prev is not None:
        return prev

    def _extract_list(raw: Any, *, completed: bool) -> tuple[MissionItemView, ...]:
        out: list[MissionItemView] = []
        for idx, entry in enumerate(_as_items(raw)):
            if not isinstance(entry, dict):
                continue
            mid = str(entry.get('missionId') or entry.get('MissionID') or entry.get('id') or idx)
            name = parse_clean_text(entry.get('name') or entry.get('Name_Localised') or entry.get('title'))
            if not name:
                continue
            out.append(MissionItemView(
                mission_id=mid,
                name=name,
                faction=parse_clean_text(entry.get('faction') or entry.get('Faction') or ''),
                destination_system=parse_clean_text(entry.get('destinationSystem') or entry.get('DestinationSystem') or ''),
                destination_station=parse_clean_text(entry.get('destinationStation') or entry.get('DestinationStation') or ''),
                reward=parse_token_int(entry.get('reward') or entry.get('Reward')),
                completed=completed,
            ))
        return tuple(out)

    # CharacterMissionsComponent provides authoritative always-on active missions (even with no menu open).
    if native_active is not None:
        active = tuple(native_active)
    else:
        active = _extract_list(mb.get('Missions') or mb.get('ActiveMissions'), completed=False)
    completed = _extract_list(mb.get('CompleteMissions'), completed=True)
    if not completed and not mb and prev is not None:
        completed = prev.completed
    return MissionsView(active=active, completed=completed)


def parse_comms_notifications_view(
    server_status: Any,
    starport_menu: Any,
    *,
    ship_snapshot: Any = None,
    prev: CommsNotificationsView | None = None,
) -> CommsNotificationsView:
    ss = _as_dict(server_status)
    sm = _as_dict(starport_menu)
    sc = getattr(ship_snapshot, 'ship_computer', None) if ship_snapshot is not None else None
    recent_raw = getattr(sc, 'recent_messages', ()) if sc is not None else ()
    new_raw = getattr(sc, 'new_log_entries', ()) if sc is not None else ()
    recent = tuple(t for t in (parse_clean_text(m) for m in recent_raw) if t)
    new_msgs = tuple(t for t in (parse_clean_text(m) for m in new_raw) if t)
    if not recent and prev is not None:
        recent = prev.recent_messages
    server_msg = parse_clean_text(ss.get('message')) or (prev.server_status_message if prev is not None else '')
    news_items: list[str] = []
    for entry in _as_items(sm.get('news')):
        if isinstance(entry, str):
            t = parse_clean_text(entry)
            if t:
                news_items.append(t)
        elif isinstance(entry, dict):
            t = parse_clean_text(entry.get('title') or entry.get('headline') or entry.get('body'))
            if t:
                news_items.append(t)
    news = tuple(news_items) if news_items else (prev.starport_news if prev is not None and 'news' not in sm else ())
    return CommsNotificationsView(
        recent_messages=recent,
        new_messages=new_msgs,
        server_status_message=server_msg,
        starport_news=news,
    )
