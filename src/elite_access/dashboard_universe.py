"""'/' modal dashboard category builder for Universe and Mining (read-only RAM hubs)."""
from __future__ import annotations

from typing import Any

from .i18n import pick, plural_en, t
from .universe_briefing import (
    drone_mode_label,
    format_distance_m,
    format_limpet_controllers_brief,
    format_signal_display_name,
    format_system_metadata_label,
    format_universe_briefing,
    humanize_resource_name,
    space_zone_label,
)


def _count_cargo_limpets(data_flow_snap: Any, cargo_inventory: list[dict[str, Any]] | None) -> int | None:
    if data_flow_snap is not None:
        inv = getattr(data_flow_snap, 'inventory_modules', None)
        items = getattr(inv, 'cargo_items', None) if inv is not None else None
        if items is not None:
            cargo_cap = getattr(inv, 'cargo_capacity', None)
            cargo_used = int(getattr(inv, 'cargo_used', 0) or 0)
            cargo_observed = bool(items) or (cargo_cap is not None and cargo_used == 0)
            if cargo_observed:
                total = 0
                for item in items:
                    nm = str(getattr(item, 'name', '') or '').strip().lower()
                    loc = str(getattr(item, 'localised_name', '') or '').strip().lower()
                    if nm in ('drones', 'limpet', 'limpets') or 'limpet' in loc:
                        total += int(getattr(item, 'count', 0) or 0)
                return total
    if isinstance(cargo_inventory, list) and (data_flow_snap is None or bool(cargo_inventory)):
        total = 0
        for entry in cargo_inventory:
            if not isinstance(entry, dict):
                continue
            nm = str(entry.get('Name') or '').strip().lower()
            loc = str(entry.get('Name_Localised') or '').strip().lower()
            if nm in ('drones', 'limpet', 'limpets') or 'limpet' in loc:
                cnt = entry.get('Count')
                if isinstance(cnt, (int, float)):
                    total += int(cnt)
        return total
    return None


def _build_zone_item(item_cls, universe_snap: Any, *, fallback_system: str) -> Any:
    if universe_snap is None:
        return item_cls(
            'um.zone',
            pick('우주 구역', 'Space zone'),
            pick('확인 불가', 'Unavailable'),
        )
    macro = getattr(universe_snap, 'macro', None)
    local = getattr(universe_snap, 'local', None)
    sys_name = (getattr(macro, 'star_system', '') if macro is not None else '') or (fallback_system or '').strip()
    zone_txt = space_zone_label(getattr(macro, 'space_zone', 'unknown') if macro is not None else 'unknown')
    bits: list[str] = []
    if sys_name:
        bits.append(sys_name)
    if zone_txt:
        bits.append(zone_txt)
    if local is not None and getattr(local, 'in_planetary_ring', False):
        ast = getattr(local, 'asteroids', ()) or ()
        d_txt = format_distance_m(getattr(local, 'nearest_surface_m', None))
        if ast and d_txt:
            bits.append(t('소행성 {n}개, 최근접 {d}', '{n_en}, nearest {d}', n=len(ast), n_en=plural_en(len(ast), 'asteroid'), d=d_txt))
        elif ast:
            bits.append(t('소행성 {n}개', '{n_en}', n=len(ast), n_en=plural_en(len(ast), 'asteroid')))

    detail_bits: list[str] = []
    if macro is not None:
        alleg = format_system_metadata_label(getattr(macro, 'allegiance', ''))
        if alleg:
            detail_bits.append(t('세력 {v}', 'Allegiance {v}', v=alleg))
        gov = format_system_metadata_label(getattr(macro, 'government', ''))
        if gov:
            detail_bits.append(t('정부 {v}', 'Government {v}', v=gov))
        econ = format_system_metadata_label(getattr(macro, 'economy', ''))
        if econ:
            detail_bits.append(t('경제 {v}', 'Economy {v}', v=econ))
        pop = getattr(macro, 'population', None)
        if isinstance(pop, int) and pop > 0:
            detail_bits.append(t('인구 {v:,}', 'Population {v:,}', v=pop))
    val = ', '.join(bits) if bits else pick('확인 불가', 'Unavailable')
    detail = f'{val}. ' + ', '.join(detail_bits) if detail_bits else None
    return item_cls('um.zone', pick('우주 구역', 'Space zone'), val, detail_text=detail)


def _build_bodies_item(item_cls, macro: Any) -> Any:
    if macro is None:
        return item_cls('um.bodies', pick('천체', 'Celestial bodies'), pick('확인 불가', 'Unavailable'))
    bodies = getattr(macro, 'bodies', ()) or ()
    if not bodies:
        return item_cls('um.bodies', pick('천체', 'Celestial bodies'), pick('감지된 천체 없음', 'No bodies detected'))
    stars = sum(1 for b in bodies if getattr(b, 'body_kind', '') == 'star')
    landable = sum(1 for b in bodies if getattr(b, 'body_kind', '') == 'landable_planet')
    planets = len(bodies) - stars
    bits: list[str] = []
    if stars:
        bits.append(t('항성 {n}개', '{n_en}', n=stars, n_en=plural_en(stars, 'star')))
    if planets:
        if landable:
            bits.append(t(
                '행성·위성 {p}개(착륙 가능 {l}개)',
                '{p_en} ({l} landable)',
                p=planets,
                p_en=plural_en(planets, 'planet'),
                l=landable,
            ))
        else:
            bits.append(t('행성·위성 {p}개', '{p_en}', p=planets, p_en=plural_en(planets, 'planet')))
    val = ', '.join(bits) + pick(' (Enter로 목록)', ' (Enter for list)')
    names = [
        (f"{b.name} ({pick('착륙 가능', 'landable')})" if getattr(b, 'body_kind', '') == 'landable_planet' else b.name)
        for b in bodies[:16]
        if getattr(b, 'name', '')
    ]
    return item_cls('um.bodies', pick('천체', 'Celestial bodies'), val, detail_text=', '.join(names) or None)


def _build_rings_item(item_cls, macro: Any) -> Any:
    if macro is None:
        return item_cls('um.rings', pick('행성 고리와 벨트', 'Rings and belts'), pick('확인 불가', 'Unavailable'))
    rings = getattr(macro, 'rings_and_belts', ()) or ()
    if not rings:
        return item_cls('um.rings', pick('행성 고리와 벨트', 'Rings and belts'), pick('없음', 'None'))
    preview = ', '.join(r.name for r in rings[:2] if getattr(r, 'name', ''))
    val = t(
        '{n}개: {preview}',
        '{n_en}: {preview}',
        n=len(rings),
        n_en=plural_en(len(rings), 'ring or belt', 'rings and belts'),
        preview=preview,
    ) if preview else t('{n}개', '{n_en}', n=len(rings), n_en=plural_en(len(rings), 'ring or belt', 'rings and belts'))
    detail = ', '.join(r.name for r in rings[:16] if getattr(r, 'name', '')) or None
    return item_cls('um.rings', pick('행성 고리와 벨트', 'Rings and belts'), val, detail_text=detail)


def _build_locations_item(item_cls, macro: Any) -> Any:
    if macro is None:
        return item_cls('um.locations', pick('정거장과 신호원', 'Stations and signals'), pick('확인 불가', 'Unavailable'))
    stations = getattr(macro, 'stations_and_ports', ()) or ()
    signals = getattr(macro, 'signals_and_sites', ()) or ()
    if not stations and not signals:
        return item_cls('um.locations', pick('정거장과 신호원', 'Stations and signals'), pick('없음', 'None'))
    bits: list[str] = []
    if stations:
        bits.append(t('정거장·기지 {n}개', '{n_en}', n=len(stations), n_en=plural_en(len(stations), 'station')))
    if signals:
        res_cnt = sum(1 for s in signals if getattr(s, 'signal_kind', '') == 'res_site')
        if res_cnt:
            bits.append(t('신호원 {n}개(자원 채취 구역 {r}개)', '{n_en} ({r} RES)', n=len(signals), n_en=plural_en(len(signals), 'signal'), r=res_cnt))
        else:
            bits.append(t('신호원 {n}개', '{n_en}', n=len(signals), n_en=plural_en(len(signals), 'signal')))
    val = ', '.join(bits) + pick(' (Enter로 목록)', ' (Enter for list)')
    detail_parts: list[str] = []
    if stations:
        detail_parts.append(
            pick('정거장: ', 'Stations: ') + ', '.join(s.name for s in stations[:10] if getattr(s, 'name', ''))
        )
    if signals:
        sig_names = [
            format_signal_display_name(getattr(s, 'name', ''), getattr(s, 'signal_kind', ''))
            for s in signals[:10]
        ]
        detail_parts.append(pick('신호원: ', 'Signals: ') + ', '.join(sig_names))
    return item_cls('um.locations', pick('정거장과 신호원', 'Stations and signals'), val, detail_text='. '.join(detail_parts) or None)


def _build_refinery_item(item_cls, data_flow_snap: Any) -> Any:
    refinery = getattr(data_flow_snap, 'refinery', None) if data_flow_snap is not None else None
    if refinery is None:
        return item_cls('um.refinery', pick('정제기', 'Refinery'), pick('확인 불가', 'Unavailable'))
    if not getattr(refinery, 'installed', False):
        return item_cls('um.refinery', pick('정제기', 'Refinery'), pick('장착되지 않음', 'Not installed'))
    occ = refinery.occupied_bins
    cap = refinery.capacity
    bits = [t('{c}칸 중 {u}칸 사용', '{u} of {c} bins occupied', c=cap, u=occ)]
    if refinery.is_jammed:
        bits.append(pick('정제기 막힘(미할당 광물 대기)', 'Refinery jammed (unallocated ore waiting)'))
    elif refinery.unallocated:
        bits.append(t('미할당 {n}건', '{n} unallocated', n=len(refinery.unallocated)))
    elif refinery.hopper:
        bits.append(t('호퍼 {n}건', '{n} in hopper', n=len(refinery.hopper)))

    detail_parts: list[str] = []
    for idx, b in enumerate(refinery.bins, start=1):
        if not b.is_empty:
            nm = humanize_resource_name(b.name) or pick('광물', 'Ore')
            detail_parts.append(t('{i}번 {n} {p}%', 'Bin {i} {n} {p}%', i=idx, n=nm, p=b.fill_pct))
    for u in refinery.unallocated:
        nm = humanize_resource_name(u.name) or pick('미할당 광물', 'Unallocated ore')
        detail_parts.append(t('미할당 {n} {p}%', 'Unallocated {n} {p}%', n=nm, p=u.fill_pct))
    for h in refinery.hopper:
        nm = humanize_resource_name(h.name) or pick('호퍼 광물', 'Hopper ore')
        detail_parts.append(t('호퍼 {n} {p}%', 'Hopper {n} {p}%', n=nm, p=h.fill_pct))
    if not detail_parts:
        detail_parts.append(pick('모든 정제 칸 비어 있음', 'All refinery bins empty'))
    return item_cls('um.refinery', pick('정제기', 'Refinery'), ', '.join(bits), detail_text=', '.join(detail_parts))


def _build_limpets_item(item_cls, ship_snap: Any, data_flow_snap: Any, cargo_inventory: list[dict[str, Any]] | None) -> Any:
    mining = getattr(ship_snap, 'mining', None) if ship_snap is not None else None
    controllers_obs = bool(mining is not None and getattr(mining, 'controllers_observed', True))
    cargo_limpets = _count_cargo_limpets(data_flow_snap, cargo_inventory)
    if not controllers_obs and cargo_limpets is None:
        return item_cls('um.limpets', pick('림펫 컨트롤러', 'Limpet controllers'), pick('확인 불가', 'Unavailable'))
    controllers = (getattr(mining, 'controllers', ()) or ()) if controllers_obs else ()
    bits: list[str] = []
    brief = format_limpet_controllers_brief(mining) if controllers_obs else ''
    if brief:
        bits.append(brief)
    elif controllers_obs:
        bits.append(pick('장착된 컨트롤러 없음', 'No controllers installed'))
    if cargo_limpets is not None:
        bits.append(t('화물칸 림펫 {n}기', '{n_en} in cargo', n=cargo_limpets, n_en=plural_en(cargo_limpets, 'limpet')))
    detail_parts: list[str] = []
    for idx, ctrl in enumerate(controllers, start=1):
        mode_s = '/'.join(drone_mode_label(m) for m in ctrl.modes) if ctrl.modes else pick('림펫', 'Limpet')
        detail_parts.append(t(
            '{i}번 {mode} 활성 {a}/{m}',
            'Controller {i} {mode} active {a}/{m}',
            i=idx,
            mode=mode_s,
            a=ctrl.active_count,
            m=ctrl.max_active,
        ))
    if cargo_limpets is not None:
        detail_parts.append(t('화물칸 림펫 {n}기', '{n_en} in cargo', n=cargo_limpets, n_en=plural_en(cargo_limpets, 'limpet')))
    return item_cls(
        'um.limpets',
        pick('림펫 컨트롤러', 'Limpet controllers'),
        ', '.join(bits) if bits else pick('확인 불가', 'Unavailable'),
        detail_text=', '.join(detail_parts) or None,
    )


def _build_ignore_list_item(item_cls, data_flow_snap: Any) -> Any:
    ign = getattr(data_flow_snap, 'ignore_list', None) if data_flow_snap is not None else None
    if ign is None:
        return item_cls('um.ignore_list', pick('광물 무시 목록', 'Ignored resources'), pick('확인 불가', 'Unavailable'))
    raw_names = getattr(ign, 'ignored_resources', ()) or ()
    if not raw_names:
        return item_cls('um.ignore_list', pick('광물 무시 목록', 'Ignored resources'), pick('비어 있음', 'Empty'))
    pretty = [p for n in raw_names if (p := humanize_resource_name(n))]
    if not pretty:
        return item_cls('um.ignore_list', pick('광물 무시 목록', 'Ignored resources'), pick('확인 불가', 'Unavailable'))
    val = t(
        '{n}개: {preview}',
        '{n_en}: {preview}',
        n=len(pretty),
        n_en=plural_en(len(pretty), 'resource'),
        preview=', '.join(pretty[:3]),
    )
    return item_cls('um.ignore_list', pick('광물 무시 목록', 'Ignored resources'), val, detail_text=', '.join(pretty))


def build_universe_mining_items(
    item_cls,
    universe_snap: Any,
    ship_snap: Any,
    data_flow_snap: Any,
    *,
    fallback_system: str = '',
    cargo_inventory: list[dict[str, Any]] | None = None,
) -> list[Any]:
    """Build all read-only items for the '/' dashboard 'Universe and Mining' category."""
    macro = getattr(universe_snap, 'macro', None) if universe_snap is not None else None
    return [
        _build_zone_item(item_cls, universe_snap, fallback_system=fallback_system),
        _build_bodies_item(item_cls, macro),
        _build_rings_item(item_cls, macro),
        _build_locations_item(item_cls, macro),
        _build_refinery_item(item_cls, data_flow_snap),
        _build_limpets_item(item_cls, ship_snap, data_flow_snap, cargo_inventory),
        _build_ignore_list_item(item_cls, data_flow_snap),
    ]


def _fallback_system_from_by_id(dashboard: Any, by_id: dict[str, Any]) -> str:
    sys_entry = by_id.get('location.system')
    return str(sys_entry.value).strip() if dashboard._entry_available(sys_entry) else ''


def build_universe_category_for_dashboard(dashboard: Any, item_cls: Any, by_id: dict[str, Any]) -> list[Any]:
    """Assemble 'Universe and Mining' category items directly for ShipDashboard."""
    cargo_snap = dashboard.engine.companion_snapshot('Cargo')
    cargo_inv = cargo_snap.get('Inventory') if isinstance(cargo_snap, dict) else None
    if isinstance(cargo_inv, list):
        raw_cnt = cargo_snap.get('Count')
        if not cargo_inv and isinstance(raw_cnt, (int, float)) and raw_cnt > 0:
            cargo_inv = None
    else:
        cargo_inv = None
    return build_universe_mining_items(
        item_cls,
        dashboard._universe_snapshot(),
        dashboard._ship_state_snapshot(),
        dashboard._data_flow_snapshot(),
        fallback_system=_fallback_system_from_by_id(dashboard, by_id),
        cargo_inventory=cargo_inv,
    )


def format_universe_quick_read(dashboard: Any, by_id: dict[str, Any]) -> str:
    """Format '/' dashboard quick-read U via UniverseHub briefing formatter."""
    return format_universe_briefing(
        dashboard._universe_snapshot(),
        ship_snap=dashboard._ship_state_snapshot(),
        data_flow_snap=dashboard._data_flow_snapshot(),
        fallback_system=_fallback_system_from_by_id(dashboard, by_id),
    )
