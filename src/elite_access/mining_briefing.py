"""Pure in-memory parsers, ignore-list matchers, and KO/EN formatters for Laser Mining."""
from __future__ import annotations

import math
import re
from typing import Any, Collection

from native.universe.models import ReferenceFrame, RingAsteroidView

from .i18n import pick, plural_en, t
from .radar_readouts import format_neutral_3d_bearing
from .star_avoidance import format_radar_distance
from .universe_briefing import (
    format_distance_m,
    format_limpet_controllers_brief,
    humanize_resource_name,
)


PROSPECTOR_REMAINING_RE = re.compile(
    r'minerals?\s+remaining\s*[:\-]?\s*([0-9]+(?:\.[0-9]+)?)\s*%',
    re.IGNORECASE,
)
_DEPLETION_TEXT_PHRASES: tuple[str, ...] = (
    'asteroid is depleted',
    'asteroid depleted',
    'resources depleted',
)
_CONTENT_LABELS: dict[str, tuple[str, str]] = {
    'high': ('함량 높음', 'High content'),
    'medium': ('함량 보통', 'Medium content'),
    'low': ('함량 낮음', 'Low content'),
}
_TOKEN_STRIP_RE = re.compile(r'^\$|(?:_name)?;$')
_KEY_NON_ALNUM_RE = re.compile(r'[^a-z0-9]+')


def normalize_resource_key(raw: str | None) -> str:
    """Normalize a mineral/commodity symbol, Frontier token, or display name for matching."""
    text = str(raw or '').strip()
    if not text:
        return ''
    text = _TOKEN_STRIP_RE.sub('', text).strip()
    if not text:
        return ''
    return _KEY_NON_ALNUM_RE.sub('', text.lower())


def build_ignore_key_set(data_flow_snap: Any) -> frozenset[str]:
    """Build a normalized lookup set from ``DataFlowSnapshot.ignore_list``."""
    ign = getattr(data_flow_snap, 'ignore_list', None) if data_flow_snap is not None else None
    raw_names = getattr(ign, 'ignored_resources', ()) if ign is not None else ()
    keys: set[str] = set()
    for raw in raw_names or ():
        k1 = normalize_resource_key(raw)
        if k1:
            keys.add(k1)
        pretty = humanize_resource_name(raw)
        k2 = normalize_resource_key(pretty)
        if k2:
            keys.add(k2)
    return frozenset(keys)


def is_resource_ignored(raw_name: str | None, ignored_keys: Collection[str]) -> bool:
    """Return True iff ``raw_name`` (or its humanized form) matches the player's ignore list."""
    if not ignored_keys or not raw_name:
        return False
    k1 = normalize_resource_key(raw_name)
    if k1 and k1 in ignored_keys:
        return True
    pretty = humanize_resource_name(raw_name)
    k2 = normalize_resource_key(pretty)
    return bool(k2 and k2 in ignored_keys)


def parse_prospector_remaining_pct(target_name: str | None) -> float | None:
    """Parse ``'Minerals Remaining NN.NN%'`` from targeted Prospector HUD text."""
    if not isinstance(target_name, str) or not target_name.strip():
        return None
    m = PROSPECTOR_REMAINING_RE.search(target_name)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0.0 or val > 100.0:
        return None
    return val


def is_depletion_ship_computer_text(raw: str | None) -> bool:
    """Return True iff a live ship-computer message reports asteroid depletion."""
    if not isinstance(raw, str) or not raw.strip():
        return False
    low = ' '.join(raw.strip().lower().split())
    return any(phrase in low for phrase in _DEPLETION_TEXT_PHRASES)


def content_tier_label(content_level: str | None) -> str:
    pair = _CONTENT_LABELS.get(str(content_level or '').strip().lower())
    return pick(pair[0], pair[1]) if pair is not None else ''


def compute_rock_surface_m(rock: RingAsteroidView, ref_frame: ReferenceFrame | None) -> float | None:
    radius_m = max(0.0, float(getattr(rock, 'radius_m', 0.0) or 0.0))
    if ref_frame is not None and ref_frame.is_valid():
        wp = getattr(rock, 'world_pos', None)
        if isinstance(wp, tuple) and len(wp) == 3:
            fwd_m, right_m, up_m = ref_frame.project_point(wp[0], wp[1], wp[2])
            dist_m = math.sqrt(fwd_m * fwd_m + right_m * right_m + up_m * up_m)
            if math.isfinite(dist_m):
                return max(0.0, dist_m - radius_m)
    raw_surf = getattr(rock, 'surface_m', None)
    if not isinstance(raw_surf, bool) and isinstance(raw_surf, (int, float)) and math.isfinite(float(raw_surf)):
        return max(0.0, float(raw_surf))
    return None


def count_native_cargo_limpets(data_flow_snap: Any) -> int | None:
    """Count limpets strictly from pure in-memory ``DataFlowSnapshot.inventory_modules``."""
    if data_flow_snap is None:
        return None
    inv = getattr(data_flow_snap, 'inventory_modules', None)
    if inv is None:
        return None
    items = getattr(inv, 'cargo_items', None)
    if items is None:
        return None
    cargo_cap = getattr(inv, 'cargo_capacity', None)
    cargo_used = int(getattr(inv, 'cargo_used', 0) or 0)
    if not items and not (cargo_cap is not None and cargo_used == 0):
        return None
    total = 0
    for item in items:
        nm = str(getattr(item, 'name', '') or '').strip().lower()
        loc = str(getattr(item, 'localised_name', '') or '').strip().lower()
        if nm in ('drones', 'limpet', 'limpets') or 'limpet' in loc:
            total += max(0, int(getattr(item, 'count', 0) or 0))
    return total


def read_native_cargo_used_and_cap(ship_snap: Any, data_flow_snap: Any) -> tuple[int, int] | None:
    """Read ``(used, capacity)`` strictly from pure in-memory ``ShipStateHub`` / ``DataFlowHub``."""
    if ship_snap is not None:
        cargo = getattr(ship_snap, 'cargo', None)
        if cargo is not None:
            cap = getattr(cargo, 'capacity', 0)
            used = getattr(cargo, 'used', 0)
            if type(cap) is int and cap > 0 and type(used) is int and used >= 0:
                return (used, cap)
    if data_flow_snap is not None:
        inv = getattr(data_flow_snap, 'inventory_modules', None)
        if inv is not None:
            cap = getattr(inv, 'cargo_capacity', None)
            used = getattr(inv, 'cargo_used', 0)
            if type(cap) is int and cap > 0 and type(used) is int and used >= 0:
                return (used, cap)
    return None


def format_prospected_asteroid_briefing(
    rock: RingAsteroidView,
    *,
    ignored_keys: Collection[str] = (),
) -> tuple[str, bool]:
    """Format a Fair-Play-gated, Ignore-List-aware KO/EN prospector mineral breakdown.

    Returns ``(spoken_text, has_wanted_minerals)``. Unprospected rocks always
    return ``('', False)`` without reading any mineral fields.
    """
    if not getattr(rock, 'is_prospected', False):
        return ('', False)

    mats = tuple(getattr(rock, 'materials', ()) or ())
    content_lbl = content_tier_label(getattr(rock, 'content_level', ''))
    raw_mlode = str(getattr(rock, 'motherlode', '') or '').strip()
    mlode_name = humanize_resource_name(raw_mlode) if raw_mlode else ''
    mlode_wanted = bool(mlode_name and not is_resource_ignored(raw_mlode, ignored_keys))

    wanted_bits: list[str] = []
    ignored_count = 0
    for mat in mats:
        raw_nm = getattr(mat, 'name', '')
        pretty = humanize_resource_name(raw_nm)
        if not pretty:
            continue
        if is_resource_ignored(raw_nm, ignored_keys):
            ignored_count += 1
            continue
        pct = float(getattr(mat, 'proportion_pct', 0.0) or 0.0)
        wanted_bits.append(f'{pretty} {pct:.1f}%')

    has_wanted = bool(wanted_bits or mlode_wanted)
    if has_wanted:
        head = (
            t('탐사 완료, {tier}', 'Prospected, {tier}', tier=content_lbl)
            if content_lbl
            else pick('탐사 완료', 'Prospected')
        )
        body_parts: list[str] = []
        if wanted_bits:
            body_parts.append(', '.join(wanted_bits[:3]))
        if mlode_wanted:
            body_parts.append(t('코어 {m}', 'core {m}', m=mlode_name))
        if ignored_count > 0:
            body_parts.append(t('무시 {n}종 제외', '{n} ignored excluded', n=ignored_count))
        return (f'{head}: {", ".join(body_parts)}', True)

    if ignored_count > 0 or (mlode_name and not mlode_wanted):
        return (
            pick(
                '탐사 완료: 모두 무시 목록 광물, 건너뛰세요',
                'Prospected: all minerals ignored, skip',
            ),
            False,
        )

    if content_lbl:
        return (t('탐사 완료, {tier}', 'Prospected, {tier}', tier=content_lbl), True)
    return ('', False)


def format_refinery_jam_alert(refinery: Any) -> str:
    """Format a concise KO/EN refinery jam intervention alert."""
    unalloc = getattr(refinery, 'unallocated', ()) or ()
    names: list[str] = []
    for slot in unalloc:
        nm = humanize_resource_name(getattr(slot, 'name', ''))
        if nm and nm not in names:
            names.append(nm)
    if names:
        return t(
            '정제기 막힘: {ores} 미할당 대기 중, 정제 칸을 비우거나 무시 목록을 확인하세요',
            'Refinery jammed: {ores} unallocated, vent a bin or check your ignore list',
            ores=', '.join(names[:2]),
        )
    return pick(
        '정제기 막힘: 모든 정제 칸이 찼고 미할당 광물이 대기 중입니다',
        'Refinery jammed: all bins full with unallocated ore waiting',
    )


def nearest_hostile_summary(radar_snap: Any) -> tuple[int, str, str]:
    """Return ``(hostile_count, bearing_text, distance_text)`` from live ``RadarSnapshot``."""
    if radar_snap is None or not getattr(radar_snap, 'visible', False):
        return (0, '', '')
    blips = getattr(radar_snap, 'blips', ()) or ()
    hostiles = [b for b in blips if getattr(b, 'affiliation', None) == 'hostile_red']
    if not hostiles:
        return (0, '', '')

    def _rank_key(b: Any) -> tuple[float, float]:
        dm = getattr(b, 'distance_m', None)
        valid_dm = (
            float(dm)
            if (not isinstance(dm, bool) and isinstance(dm, (int, float)) and math.isfinite(float(dm)) and float(dm) >= 0.0)
            else 1e12
        )
        r2 = float(getattr(b, 'x', 0.0)) ** 2 + float(getattr(b, 'y', 0.0)) ** 2 + float(getattr(b, 'z', 0.0)) ** 2
        return (valid_dm, r2)

    nearest = min(hostiles, key=_rank_key)
    bearing = format_neutral_3d_bearing(
        getattr(nearest, 'x', 0.0),
        getattr(nearest, 'y', 0.0),
        getattr(nearest, 'z', 0.0),
    )
    dm = getattr(nearest, 'distance_m', None)
    dist_s = (
        format_radar_distance(float(dm))
        if (not isinstance(dm, bool) and isinstance(dm, (int, float)) and math.isfinite(float(dm)) and float(dm) >= 0.0)
        else ''
    )
    return (len(hostiles), bearing, dist_s)


def format_mining_status(
    *,
    universe_snap: Any = None,
    ship_snap: Any = None,
    data_flow_snap: Any = None,
    ref_frame: ReferenceFrame | None = None,
    hud_target_name: str | None = None,
    active_mining_id: tuple[int, int] | None = None,
    depleted_ids: Collection[tuple[int, int]] = (),
    visited_count: int = 0,
    depleted_count: int = 0,
) -> str:
    """Format full on-demand KO/EN mining, refinery, limpet, and cargo status (Left Alt+K)."""
    parts: list[str] = []
    local = getattr(universe_snap, 'local', None) if universe_snap is not None else None
    in_ring = bool(local is not None and getattr(local, 'in_planetary_ring', False))
    asteroids: tuple[RingAsteroidView, ...] = tuple(getattr(local, 'asteroids', ()) or ()) if in_ring else ()
    ignored_keys = build_ignore_key_set(data_flow_snap)

    # 1. Active mining asteroid / ring prospecting ledger
    if in_ring:
        asteroids_by_id = {r.persist_id: r for r in asteroids}
        held_rock = asteroids_by_id.get(active_mining_id) if active_mining_id is not None else None
        rem_pct = parse_prospector_remaining_pct(hud_target_name)
        if held_rock is not None and held_rock.is_prospected:
            surf_s = format_distance_m(compute_rock_surface_m(held_rock, ref_frame))
            detail_bits = [
                f'{humanize_resource_name(m.name)} {m.proportion_pct:.1f}%'
                for m in held_rock.materials[:3]
                if humanize_resource_name(m.name) and not is_resource_ignored(m.name, ignored_keys)
            ]
            raw_mlode = str(getattr(held_rock, 'motherlode', '') or '').strip()
            mlode_nm = humanize_resource_name(raw_mlode) if raw_mlode else ''
            if mlode_nm and not is_resource_ignored(raw_mlode, ignored_keys):
                detail_bits.append(t('코어 {m}', 'core {m}', m=mlode_nm))
            head = (
                t('채굴 중 소행성 {d}', 'Mining asteroid {d}', d=surf_s)
                if surf_s
                else pick('채굴 중 소행성', 'Mining asteroid')
            )
            if detail_bits:
                head = f'{head}: {", ".join(detail_bits)}'
            if rem_pct is not None:
                head += t(', 잔여 {p:.0f}%', ', {p:.0f}% remaining', p=rem_pct)
            parts.append(head)
        elif asteroids:
            depleted_set = frozenset(depleted_ids)
            unprospected = [
                r for r in asteroids
                if not getattr(r, 'is_prospected', False)
                and not getattr(r, 'is_depleted', False)
                and r.persist_id not in depleted_set
            ]
            if unprospected:
                dists = [d for r in unprospected if (d := compute_rock_surface_m(r, ref_frame)) is not None]
                nearest_u = format_distance_m(min(dists)) if dists else ''
                parts.append(
                    t(
                        '미탐사 소행성 {n}개, 최근접 {d}',
                        '{n_en}, nearest {d}',
                        n=len(unprospected),
                        n_en=plural_en(len(unprospected), 'unprospected asteroid'),
                        d=nearest_u,
                    )
                    if nearest_u
                    else t(
                        '미탐사 소행성 {n}개',
                        '{n_en}',
                        n=len(unprospected),
                        n_en=plural_en(len(unprospected), 'unprospected asteroid'),
                    )
                )
            else:
                parts.append(pick('주변 미탐사 소행성 없음', 'No unprospected asteroids nearby'))

        if visited_count > 0:
            if depleted_count > 0:
                parts.append(t(
                    '이 고리 탐사 {v}개, 고갈 {d}개',
                    '{v} prospected in ring, {d} depleted',
                    v=visited_count,
                    d=depleted_count,
                ))
            else:
                parts.append(t(
                    '이 고리 탐사 {v}개',
                    '{v} prospected in ring',
                    v=visited_count,
                ))

    # 2. Refinery bins & jam/unallocated status
    refinery = getattr(data_flow_snap, 'refinery', None) if data_flow_snap is not None else None
    if refinery is not None:
        if not getattr(refinery, 'installed', False):
            parts.append(pick('정제기 미장착', 'No refinery installed'))
        else:
            occ = refinery.occupied_bins
            cap = refinery.capacity
            ref_head = t('정제기 {u}/{c}칸', 'Refinery {u}/{c} bins', u=occ, c=cap)
            if refinery.is_jammed:
                ref_head += pick(', 막힘 주의', ', jammed')
            elif refinery.unallocated:
                ref_head += t(', 미할당 {n}건', ', {n} unallocated', n=len(refinery.unallocated))
            bin_bits: list[str] = []
            for b in refinery.bins:
                if b.is_empty:
                    continue
                nm = humanize_resource_name(b.name) or pick('광물', 'Ore')
                bin_bits.append(f'{nm} {b.fill_pct}%')
                if len(bin_bits) >= 4:
                    break
            if bin_bits:
                ref_head += f' ({", ".join(bin_bits)})'
            parts.append(ref_head)

    # 3. Limpet controllers & cargo limpets
    mining_view = getattr(ship_snap, 'mining', None) if ship_snap is not None else None
    limpet_brief = format_limpet_controllers_brief(mining_view)
    cargo_limpets = count_native_cargo_limpets(data_flow_snap)
    limpet_bits: list[str] = []
    if limpet_brief:
        limpet_bits.append(limpet_brief)
    if cargo_limpets is not None:
        limpet_bits.append(t(
            '화물칸 림펫 {n}기',
            '{n_en} in cargo',
            n=cargo_limpets,
            n_en=plural_en(cargo_limpets, 'limpet'),
        ))
    if limpet_bits:
        parts.append(', '.join(limpet_bits))

    # 4. Cargo hold capacity & mineral tonnage
    cargo_pair = read_native_cargo_used_and_cap(ship_snap, data_flow_snap)
    if cargo_pair is not None:
        used, cap = cargo_pair
        ore_t = max(0, used - cargo_limpets) if cargo_limpets is not None else None
        cargo_s = t('화물 {u}/{c}톤', 'Cargo {u}/{c}t', u=used, c=cap)
        if used >= cap:
            cargo_s += pick('(가득 참)', ' (full)')
        elif ore_t is not None and ore_t > 0:
            cargo_s += t('(광물 {ore}톤)', ' ({ore}t ore)', ore=ore_t)
        parts.append(cargo_s)

    # 5. Ignore list count (when non-empty)
    ign = getattr(data_flow_snap, 'ignore_list', None) if data_flow_snap is not None else None
    ign_raw = getattr(ign, 'ignored_resources', ()) if ign is not None else ()
    if ign_raw:
        parts.append(t('무시 목록 {n}종', '{n} ignored', n=len(ign_raw)))

    if not parts:
        return pick(
            '채굴 상태를 아직 읽지 못했습니다. 인게임 함선 상태에서 다시 시도하세요.',
            'Mining status is not available yet. Try again while in your ship.',
        )
    return '. '.join(parts)
