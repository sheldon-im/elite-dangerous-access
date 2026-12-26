"""Concise bilingual (KO/EN) universe & mining briefing formatters for Left Alt + U and '/'."""
from __future__ import annotations

import math
import time
from typing import Any

from native.frontier_tokens import clean_frontier_text

from .i18n import pick, plural_en, t


_FACTION_ALLEGIANCE_TOKENS: dict[str, str] = {
    '$faction_federation;': 'Federation',
    '$faction_empire;': 'Empire',
    '$faction_alliance;': 'Alliance',
    '$faction_independent;': 'Independent',
    '$faction_pilotsfederation;': 'Pilots Federation',
    '$faction_guardian;': 'Guardian',
    '$faction_thargoid;': 'Thargoid',
    '$faction_none;': '',
}

_SCENARIO_SIGNAL_TOKENS: dict[str, str] = {
    '$multiplayer_scenario14_title;': 'Resource Extraction Site',
    '$multiplayer_scenario42_title;': 'Nav Beacon',
    '$multiplayer_scenario77_title;': 'Resource Extraction Site [Low]',
    '$multiplayer_scenario78_title;': 'Resource Extraction Site [High]',
    '$multiplayer_scenario79_title;': 'Resource Extraction Site [Hazardous]',
    '$multiplayer_scenario80_title;': 'Compromised Nav Beacon',
}

_SIGNAL_KIND_FALLBACK: dict[str, tuple[str, str]] = {
    'res_site': ('자원 채취 구역', 'Resource Extraction Site'),
    'nav_beacon': ('항법 비콘', 'Nav Beacon'),
    'uss': ('미확인 신호원', 'Signal Source'),
}


_SPACE_ZONE_LABELS: dict[str, tuple[str, str]] = {
    'planetary_ring': ('행성 고리 내부', 'inside planetary ring'),
    'normal_space': ('일반 우주', 'normal space'),
    'supercruise': ('슈퍼크루즈', 'Supercruise'),
    'hyperspace': ('하이퍼스페이스', 'hyperspace'),
    'docked': ('도킹 상태', 'docked'),
    'landed': ('행성 착륙 상태', 'landed on surface'),
}

_OFFICIAL_COMMODITY_NAMES: dict[str, str] = {
    'lowtemperaturediamond': 'Low Temperature Diamonds',
    'voidopals': 'Void Opals',
    'opal': 'Void Opals',
    'liquidoxygen': 'Liquid Oxygen',
    'hydrogenperoxide': 'Hydrogen Peroxide',
    'lithiumhydroxide': 'Lithium Hydroxide',
    'methaneclathrate': 'Methane Clathrate',
    'methanolmonohydratecrystals': 'Methanol Monohydrate Crystals',
    'grandidierite': 'Grandidierite',
    'alexandrite': 'Alexandrite',
    'benitoite': 'Benitoite',
    'monazite': 'Monazite',
    'musgravite': 'Musgravite',
    'rhodplumsite': 'Rhodplumsite',
    'serendibite': 'Serendibite',
    'bromellite': 'Bromellite',
    'platinum': 'Platinum',
    'painite': 'Painite',
    'osmium': 'Osmium',
    'palladium': 'Palladium',
    'tritium': 'Tritium',
    'bertrandite': 'Bertrandite',
    'gallite': 'Gallite',
    'indite': 'Indite',
    'lepidolite': 'Lepidolite',
    'praseodymium': 'Praseodymium',
    'samarium': 'Samarium',
    'uraninite': 'Uraninite',
    'bauxite': 'Bauxite',
    'coltan': 'Coltan',
    'rutile': 'Rutile',
    'cobalt': 'Cobalt',
    'gold': 'Gold',
    'silver': 'Silver',
    'water': 'Water',
    'drones': 'Limpet',
    'limpet': 'Limpet',
}

_DRONE_MODE_LABELS: dict[str, tuple[str, str]] = {
    'collector': ('수집', 'Collector'),
    'prospector': ('탐사', 'Prospector'),
    'hatch_breaker': ('해치 파괴', 'Hatch Breaker'),
    'fuel_transfer': ('연료 전송', 'Fuel Transfer'),
    'repair': ('수리', 'Repair'),
    'research': ('연구', 'Research'),
    'decontamination': ('제독', 'Decontamination'),
    'recon': ('정찰', 'Recon'),
}


def space_zone_label(zone: str | None) -> str:
    pair = _SPACE_ZONE_LABELS.get(str(zone or '').strip().lower())
    return pick(pair[0], pair[1]) if pair is not None else ''


def drone_mode_label(mode: str) -> str:
    pair = _DRONE_MODE_LABELS.get(str(mode or '').strip().lower())
    if pair is not None:
        return pick(pair[0], pair[1])
    return str(mode or '').replace('_', ' ').strip().title()


def humanize_resource_name(raw: str | None) -> str:
    key = str(raw or '').strip()
    if not key:
        return ''
    low = key.lower()
    if low in _OFFICIAL_COMMODITY_NAMES:
        return _OFFICIAL_COMMODITY_NAMES[low]
    if '$' in key or ';' in key:
        key = clean_frontier_text(key)
        if not key:
            return ''
        low = key.lower()
        if low in _OFFICIAL_COMMODITY_NAMES:
            return _OFFICIAL_COMMODITY_NAMES[low]
    if key.islower():
        return key.replace('_', ' ').title()
    return key


def format_system_metadata_label(raw: str | None) -> str:
    """Resolve known Frontier allegiance/gov/economy tokens and fail closed on unknown raw tokens."""
    text = str(raw or '').strip()
    if not text:
        return ''
    low = text.lower()
    if low in _FACTION_ALLEGIANCE_TOKENS:
        return _FACTION_ALLEGIANCE_TOKENS[low]
    cleaned = clean_frontier_text(text)
    if not cleaned:
        return ''
    if cleaned.islower():
        return cleaned.replace('_', ' ').title()
    return cleaned


def format_signal_display_name(name: str | None, signal_kind: str = '') -> str:
    """Resolve verified Frontier scenario tokens (RES / Nav Beacon) and fail closed on raw tokens."""
    text = str(name or '').strip()
    if text:
        low = text.lower()
        if low in _SCENARIO_SIGNAL_TOKENS:
            return _SCENARIO_SIGNAL_TOKENS[low]
        cleaned = clean_frontier_text(text)
        if cleaned:
            return cleaned
    pair = _SIGNAL_KIND_FALLBACK.get(str(signal_kind or '').strip().lower())
    return pick(pair[0], pair[1]) if pair is not None else pick('신호원', 'Signal Source')


def format_distance_m(dist_m: float | None) -> str:
    if dist_m is None or not math.isfinite(dist_m) or dist_m < 0.0:
        return ''
    if dist_m >= 1000.0:
        return f'{dist_m / 1000.0:.1f}km' if pick('ko', 'en') == 'ko' else f'{dist_m / 1000.0:.1f} km'
    rounded = int(round(dist_m))
    return f'{rounded}m' if pick('ko', 'en') == 'ko' else f'{rounded} m'


def format_limpet_controllers_brief(mining_view: Any) -> str:
    """Return concise KO/EN limpet controller status without double-counting multi-limpets."""
    if mining_view is None or not getattr(mining_view, 'controllers_observed', True):
        return ''
    controllers = getattr(mining_view, 'controllers', ()) or ()
    if not controllers:
        return ''
    has_multi = any(getattr(c, 'is_multi_mode', False) for c in controllers)
    if has_multi:
        parts: list[str] = []
        for ctrl in controllers:
            modes = getattr(ctrl, 'modes', ()) or ()
            lbl = '/'.join(drone_mode_label(m) for m in modes) if modes else pick('림펫', 'Limpet')
            parts.append(f'{lbl} {ctrl.active_count}/{ctrl.max_active}')
        return ', '.join(parts)
    parts = []
    if getattr(mining_view, 'has_collector', False):
        parts.append(t(
            '수집 림펫 {a}/{m}',
            'collectors {a}/{m}',
            a=mining_view.active_collectors,
            m=mining_view.max_collectors,
        ))
    if getattr(mining_view, 'has_prospector', False):
        parts.append(t(
            '탐사 림펫 {a}/{m}',
            'prospectors {a}/{m}',
            a=mining_view.active_prospectors,
            m=mining_view.max_prospectors,
        ))
    other = [c for c in controllers if not c.is_collector and not c.is_prospector]
    for ctrl in other:
        modes = getattr(ctrl, 'modes', ()) or ()
        lbl = '/'.join(drone_mode_label(m) for m in modes) if modes else pick('림펫', 'Limpet')
        parts.append(f'{lbl} {ctrl.active_count}/{ctrl.max_active}')
    return ', '.join(parts)


def format_universe_briefing(
    universe_snap: Any,
    *,
    ship_snap: Any = None,
    data_flow_snap: Any = None,
    fallback_system: str = '',
) -> str:
    """Format a concise one-shot spoken briefing for Left Alt + U and '/' quick-read U."""
    if universe_snap is None:
        return pick(
            '주변 우주 정보를 아직 읽지 못했습니다. 인게임 함선 상태에서 다시 시도하세요.',
            'Surrounding universe data is not available yet. Try again while in your ship.',
        )

    macro = getattr(universe_snap, 'macro', None)
    local = getattr(universe_snap, 'local', None)
    sys_name = (getattr(macro, 'star_system', '') if macro is not None else '') or (fallback_system or '').strip()
    zone_txt = space_zone_label(getattr(macro, 'space_zone', 'unknown') if macro is not None else 'unknown')

    parts: list[str] = []
    if sys_name and zone_txt:
        parts.append(f'{sys_name}, {zone_txt}')
    elif sys_name:
        parts.append(sys_name)
    elif zone_txt:
        parts.append(zone_txt)

    in_ring = bool(local is not None and getattr(local, 'in_planetary_ring', False))
    if in_ring:
        asteroids = getattr(local, 'asteroids', ()) or ()
        nearest = getattr(local, 'nearest_surface_m', None)
        if asteroids:
            dist_s = format_distance_m(nearest)
            if dist_s:
                parts.append(t(
                    '근처 소행성 {n}개, 최근접 {d}',
                    '{n_en}, nearest {d}',
                    n=len(asteroids),
                    n_en=plural_en(len(asteroids), 'nearby asteroid'),
                    d=dist_s,
                ))
            else:
                parts.append(t(
                    '근처 소행성 {n}개',
                    '{n_en}',
                    n=len(asteroids),
                    n_en=plural_en(len(asteroids), 'nearby asteroid'),
                ))
            prospected = [a for a in asteroids if getattr(a, 'is_prospected', False)]
            if prospected:
                top_bits: list[str] = []
                for rock in prospected[:2]:
                    mats = getattr(rock, 'materials', ()) or ()
                    if mats:
                        m0 = mats[0]
                        top_bits.append(f'{humanize_resource_name(m0.name)} {m0.proportion_pct:.1f}%')
                if top_bits:
                    parts.append(t(
                        '탐사 완료 {n}개({top})',
                        '{n} prospected ({top})',
                        n=len(prospected),
                        top=', '.join(top_bits),
                    ))
                else:
                    parts.append(t('탐사 완료 소행성 {n}개', '{n} prospected', n=len(prospected)))
        else:
            parts.append(pick('행성 고리 활성 영역 감지됨', 'Planetary ring field detected'))

    # Concise mining equipment state when in ring or when refinery/limpets exist
    refinery = getattr(data_flow_snap, 'refinery', None) if data_flow_snap is not None else None
    mining = getattr(ship_snap, 'mining', None) if ship_snap is not None else None
    if refinery is not None and getattr(refinery, 'installed', False) and (in_ring or refinery.occupied_bins > 0 or refinery.is_jammed):
        jam_s = pick(', 정제기 막힘 주의', ', refinery jammed') if refinery.is_jammed else ''
        parts.append(t(
            '정제기 {u}/{c}칸{jam}',
            'refinery {u}/{c} bins{jam}',
            u=refinery.occupied_bins,
            c=refinery.capacity,
            jam=jam_s,
        ))
    limpet_brief = format_limpet_controllers_brief(mining)
    if limpet_brief and (in_ring or (mining is not None and mining.total_active_limpets > 0)):
        parts.append(limpet_brief)

    # Macro topology counts
    if macro is not None:
        bodies = getattr(macro, 'bodies', ()) or ()
        rings = getattr(macro, 'rings_and_belts', ()) or ()
        stations = getattr(macro, 'stations_and_ports', ()) or ()
        signals = getattr(macro, 'signals_and_sites', ()) or ()
        topo_bits: list[str] = []
        if bodies:
            topo_bits.append(t('천체 {n}개', '{n_en}', n=len(bodies), n_en=plural_en(len(bodies), 'body', 'bodies')))
        if rings:
            topo_bits.append(t('고리·벨트 {n}개', '{n_en}', n=len(rings), n_en=plural_en(len(rings), 'ring or belt', 'rings and belts')))
        if stations:
            topo_bits.append(t('정거장·기지 {n}개', '{n_en}', n=len(stations), n_en=plural_en(len(stations), 'station')))
        if signals:
            res_cnt = sum(1 for s in signals if getattr(s, 'signal_kind', '') == 'res_site')
            if res_cnt:
                topo_bits.append(t(
                    '신호원 {n}개(자원 채취 구역 {r}개)',
                    '{n_en} ({r} RES)',
                    n=len(signals),
                    n_en=plural_en(len(signals), 'signal'),
                    r=res_cnt,
                ))
            else:
                topo_bits.append(t('신호원 {n}개', '{n_en}', n=len(signals), n_en=plural_en(len(signals), 'signal')))
        if topo_bits:
            parts.append(', '.join(topo_bits))
        if rings and not in_ring:
            ring_names = [r.name for r in rings[:2] if getattr(r, 'name', '')]
            if ring_names:
                parts.append(t('주요 고리: {names}', 'Rings: {names}', names=', '.join(ring_names)))

    if not parts:
        return pick('주변 우주 데이터 확인 불가', 'Surrounding universe data unavailable')
    return '. '.join(parts)


def dispatch_universe_status_hotkey(host: Any, provider_cls: type) -> None:
    """Execute the Left Alt + U surround-space/mining briefing hotkey (speech before record)."""
    if host._hotkey_out_of_game_blocked():
        return
    uni_snap = None
    if isinstance(host.provider, provider_cls):
        uni_snap = host.provider.request_universe_snapshot(force_macro=True, timeout=0.8)
        if not host._refresh_owner_after_blocking_call():
            return
        if uni_snap is None:
            uni_snap = host.provider.latest_universe_snapshot(max_age_s=15.0)
    elif callable(getattr(host, '_latest_universe_snapshot', None)):
        uni_snap = host._latest_universe_snapshot()
    ship_fn = getattr(host, '_latest_ship_state_snapshot', None)
    df_fn = getattr(host, '_latest_data_flow_snapshot', None)
    ship_snap = ship_fn() if callable(ship_fn) else None
    df_snap = df_fn() if callable(df_fn) else None
    raw_sys = host._read_valid_state('location.system')
    fallback_sys = raw_sys.strip() if isinstance(raw_sys, str) else ''
    text = format_universe_briefing(
        uni_snap,
        ship_snap=ship_snap,
        data_flow_snap=df_snap,
        fallback_system=fallback_sys,
    )
    msg = host.engine.make_message(
        text, 55, f'hud:universe_status:{time.monotonic_ns()}', scope='hud_query',
    )
    host.deliver([msg])
    host.record('system', 'universe_status_read', {
        'text': text,
        'has_universe_snap': uni_snap is not None,
        'star_system': (
            getattr(getattr(uni_snap, 'macro', None), 'star_system', '')
            if uni_snap is not None
            else fallback_sys
        ),
        'in_planetary_ring': bool(
            uni_snap is not None
            and getattr(getattr(uni_snap, 'local', None), 'in_planetary_ring', False)
        ),
    })
