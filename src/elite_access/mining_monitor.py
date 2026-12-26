"""Pure in-memory Laser Mining event monitor and entity-ID visited/depleted ledger.

Strict architectural invariants:
- 100% pure in-memory: consumes ``UniverseSnapshot`` / ``UniverseEvent``,
  ``ShipStateSnapshot``, ``DataFlowSnapshot``, ``RadarSnapshot``, and live
  in-memory HUD / ShipComputer text only (zero ``Journal.*.log`` dependencies).
- Fair-Play Gate: never reads or announces asteroid minerals, content tier, or
  motherlode unless ``rock.is_prospected`` is explicitly True.
- Active Mining Aim Hold: when a Prospector Limpet latches onto a rock with
  non-ignored minerals within ``ACTIVE_MINING_HOLD_MAX_RANGE_M`` (600 m), holds
  that asteroid's ``persist_id`` for ``MiningSonarEngine`` until 0% depletion or
  departure beyond 600 m, then releases automatically to the next unprospected rock.
- Non-hazard gating: suppresses automatic mining speech while docked, landed, in
  Supercruise/hyperspace, in menus/panels, dashboard open, unfocused, or outside
  the main ship, with symmetrical state resets on ring exit or session reset.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import time
from typing import Any, Callable, Sequence

from native.universe.models import AsteroidMaterialView, ReferenceFrame, RingAsteroidView

from .accessibility import CRITICAL, FOCUS, WARNING
from .i18n import pick, plural_en, t
from .mining_briefing import (
    PROSPECTOR_REMAINING_RE,
    build_ignore_key_set,
    compute_rock_surface_m,
    count_native_cargo_limpets,
    format_mining_status,
    format_prospected_asteroid_briefing,
    format_refinery_jam_alert,
    is_depletion_ship_computer_text,
    is_resource_ignored,
    nearest_hostile_summary,
    normalize_resource_key,
    parse_prospector_remaining_pct,
    read_native_cargo_used_and_cap,
)
from .mining_sonar_math import ACTIVE_MINING_HOLD_MAX_RANGE_M
from .universe_briefing import format_distance_m


__all__ = [
    'AsteroidHistoryEntry',
    'CARGO_WARN_PCT',
    'CARGO_WARN_REARM_PCT',
    'DEPLETION_FALLBACK_RANGE_M',
    'LOW_LIMPET_THRESHOLD',
    'MiningMonitor',
    'MiningMonitorOutput',
    'PROSPECTOR_REMAINING_RE',
    'PROSPECT_DEFER_MAX_S',
    'build_ignore_key_set',
    'format_mining_status',
    'format_prospected_asteroid_briefing',
    'is_depletion_ship_computer_text',
    'is_resource_ignored',
    'normalize_resource_key',
    'parse_prospector_remaining_pct',
]

CARGO_WARN_PCT = 0.90
CARGO_WARN_REARM_PCT = 0.80
LOW_LIMPET_THRESHOLD = 3
DEPLETION_FALLBACK_RANGE_M = 650.0
PROSPECT_DEFER_MAX_S = 15.0


@dataclass
class AsteroidHistoryEntry:
    """Session-scoped entity-ID record for one prospected/depleted ring asteroid."""

    persist_id: tuple[int, int]
    prospected_mono: float
    announced: bool = False
    depleted: bool = False
    depleted_mono: float | None = None
    content_level: str = ''
    materials: tuple[AsteroidMaterialView, ...] = ()
    motherlode: str = ''
    all_ignored: bool = False
    last_surface_m: float | None = None


@dataclass
class MiningMonitorOutput:
    """Single-tick evaluation output from ``MiningMonitor.update``."""

    alerts: list[tuple[str, int, str]] = field(default_factory=list)
    active_mining_persist_id: tuple[int, int] | None = None
    active_mining_changed: bool = False
    depleted_ids: frozenset[tuple[int, int]] = frozenset()
    consumed_depletion_text: bool = False


class MiningMonitor:
    """Stateful pure in-memory Laser Mining event detector, ledger, and status formatter."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        depletion_cooldown_s: float = 6.0,
        refinery_jam_cooldown_s: float = 15.0,
        collectors_zero_cooldown_s: float = 20.0,
        scan_cooldown_s: float = 12.0,
        hostile_cooldown_s: float = 15.0,
        hostile_rearm_clear_s: float = 4.0,
        hold_max_range_m: float = ACTIVE_MINING_HOLD_MAX_RANGE_M,
    ) -> None:
        self._clock = clock
        self._depletion_cooldown_s = max(1.0, float(depletion_cooldown_s))
        self._refinery_jam_cooldown_s = max(1.0, float(refinery_jam_cooldown_s))
        self._collectors_zero_cooldown_s = max(1.0, float(collectors_zero_cooldown_s))
        self._scan_cooldown_s = max(1.0, float(scan_cooldown_s))
        self._hostile_cooldown_s = max(1.0, float(hostile_cooldown_s))
        self._hostile_rearm_clear_s = max(0.5, float(hostile_rearm_clear_s))
        self._hold_max_range_m = max(100.0, float(hold_max_range_m))
        self.reset()

    def reset(self) -> None:
        """Symmetrically clear all ring history, active hold, and alert latches."""
        self._in_ring: bool = False
        self._ring_addr: int = 0
        self._seeded_ring: bool = False
        self._history: dict[tuple[int, int], AsteroidHistoryEntry] = {}
        self._active_mining_id: tuple[int, int] | None = None
        self._last_depletion_alert_mono: float = -1e9
        self._prev_prospector_rem_pct: float | None = None

        self._prev_refinery_jammed: bool = False
        self._last_refinery_jam_mono: float = -1e9

        self._prev_active_collectors: int | None = None
        self._last_collectors_zero_mono: float = -1e9
        self._prev_cargo_limpets: int | None = None
        self._low_limpets_latched: bool = False
        self._empty_limpets_latched: bool = False

        self._prev_cargo_used: int | None = None
        self._cargo_90_latched: bool = False
        self._cargo_100_latched: bool = False

        self._prev_being_scanned: bool = False
        self._last_scan_mono: float = -1e9
        self._hostile_latched: bool = False
        self._hostile_clear_since: float | None = None
        self._last_hostile_mono: float = -1e9

    def _reset_ring_session(self) -> None:
        self._ring_addr = 0
        self._seeded_ring = False
        self._history.clear()
        self._active_mining_id = None
        self._prev_prospector_rem_pct = None
        self._prev_refinery_jammed = False
        self._prev_active_collectors = None
        self._prev_cargo_limpets = None
        self._low_limpets_latched = False
        self._empty_limpets_latched = False
        self._prev_cargo_used = None
        self._cargo_90_latched = False
        self._cargo_100_latched = False
        self._prev_being_scanned = False
        self._hostile_latched = False
        self._hostile_clear_since = None

    @property
    def active_mining_persist_id(self) -> tuple[int, int] | None:
        return self._active_mining_id

    def depleted_ids(self) -> frozenset[tuple[int, int]]:
        return frozenset(pid for pid, entry in self._history.items() if entry.depleted)

    def visited_count(self) -> int:
        return len(self._history)

    def depleted_count(self) -> int:
        return sum(1 for entry in self._history.values() if entry.depleted)

    def status(self) -> dict[str, Any]:
        aid = self._active_mining_id
        return {
            'in_ring': self._in_ring,
            'visited_count': len(self._history),
            'depleted_count': self.depleted_count(),
            'active_mining_hold': aid is not None,
            'active_mining_key': f'{aid[0]:016x}:{aid[1]:08x}' if aid is not None else None,
            'prospector_remaining_pct': self._prev_prospector_rem_pct,
        }

    def _select_depletion_target(
        self,
        asteroids: Sequence[RingAsteroidView],
        ref_frame: ReferenceFrame | None,
    ) -> tuple[int, int] | None:
        if self._active_mining_id is not None:
            entry = self._history.get(self._active_mining_id)
            if entry is None or not entry.depleted:
                return self._active_mining_id
        best_pid: tuple[int, int] | None = None
        best_dist = DEPLETION_FALLBACK_RANGE_M + 1.0
        for rock in asteroids:
            if not getattr(rock, 'is_prospected', False):
                continue
            pid = getattr(rock, 'persist_id', None)
            if pid is None:
                continue
            entry = self._history.get(pid)
            if entry is not None and entry.depleted:
                continue
            surf = compute_rock_surface_m(rock, ref_frame)
            if surf is not None and surf <= DEPLETION_FALLBACK_RANGE_M and surf < best_dist:
                best_dist = surf
                best_pid = pid
        return best_pid

    def _mark_depleted(
        self,
        pid: tuple[int, int] | None,
        *,
        now_mono: float,
        allow_speech: bool,
        mining_sonar_enabled: bool,
        alerts: list[tuple[str, int, str]],
    ) -> bool:
        already_depleted = False
        if pid is not None:
            entry = self._history.get(pid)
            if entry is None:
                entry = AsteroidHistoryEntry(persist_id=pid, prospected_mono=now_mono, announced=True)
                self._history[pid] = entry
            if entry.depleted:
                already_depleted = True
            else:
                entry.depleted = True
                entry.depleted_mono = now_mono
            if self._active_mining_id == pid:
                self._active_mining_id = None
        if already_depleted:
            return False
        if allow_speech and (now_mono - self._last_depletion_alert_mono) >= self._depletion_cooldown_s:
            self._last_depletion_alert_mono = now_mono
            if mining_sonar_enabled:
                text = pick(
                    '소행성 고갈, 다음 미탐사 소행성으로 전환합니다',
                    'Asteroid depleted, switching to next unprospected asteroid',
                )
            else:
                text = pick('소행성 고갈', 'Asteroid depleted')
            alerts.append((text, FOCUS + 5, 'mining:asteroid_depleted'))
            return True
        return False

    def _evaluate_limpet_and_cargo_alerts(
        self,
        *,
        ts: float,
        mining_view: Any,
        ship_snap: Any,
        data_flow_snap: Any,
        allow_speech: bool,
        quiet: bool,
        alerts: list[tuple[str, int, str]],
    ) -> int | None:
        cargo_limpets = count_native_cargo_limpets(data_flow_snap)
        announced_empty_limpets = False
        if mining_view is not None and getattr(mining_view, 'controllers_observed', True):
            if getattr(mining_view, 'has_collector', False):
                act_col = int(mining_view.active_collectors)
                prev_col = self._prev_active_collectors
                self._prev_active_collectors = act_col
                if prev_col is not None and prev_col > 0 and act_col == 0:
                    if allow_speech and (ts - self._last_collectors_zero_mono) >= self._collectors_zero_cooldown_s:
                        self._last_collectors_zero_mono = ts
                        if cargo_limpets == 0:
                            announced_empty_limpets = True
                            self._empty_limpets_latched = True
                            text = pick(
                                '활성 수집 림펫 0기, 화물칸에 남은 림펫이 없습니다',
                                '0 active collector limpets, no limpets left in cargo',
                            )
                        elif cargo_limpets is not None:
                            text = t(
                                '활성 수집 림펫 0기, 화물칸 림펫 {n}기 남음',
                                '0 active collector limpets, {n} left in cargo',
                                n=cargo_limpets,
                            )
                        else:
                            text = pick('활성 수집 림펫 0기', '0 active collector limpets')
                        alerts.append((text, 70, 'mining:collectors_zero'))

            has_any_ctrl = bool(getattr(mining_view, 'has_collector', False) or getattr(mining_view, 'has_prospector', False))
            if has_any_ctrl and cargo_limpets is not None:
                prev_limp = self._prev_cargo_limpets
                self._prev_cargo_limpets = cargo_limpets
                if cargo_limpets > LOW_LIMPET_THRESHOLD:
                    self._low_limpets_latched = False
                    self._empty_limpets_latched = False
                elif cargo_limpets == 0:
                    if (
                        prev_limp is not None
                        and prev_limp > 0
                        and not self._empty_limpets_latched
                        and not announced_empty_limpets
                        and allow_speech
                    ):
                        self._empty_limpets_latched = True
                        alerts.append((
                            pick('화물칸 림펫 모두 소진', 'Out of limpets in cargo'),
                            75,
                            'mining:limpets_empty',
                        ))
                elif prev_limp is not None and prev_limp > cargo_limpets and not self._low_limpets_latched and allow_speech and not quiet:
                    self._low_limpets_latched = True
                    alerts.append((
                        t('화물칸 림펫 부족, {n}기 남음', 'Limpets running low, {n} remaining', n=cargo_limpets),
                        65,
                        'mining:limpets_low',
                    ))

        cargo_pair = read_native_cargo_used_and_cap(ship_snap, data_flow_snap)
        ore_tonnes: int | None = None
        if cargo_pair is not None:
            used, cap = cargo_pair
            ore_tonnes = max(0, used - cargo_limpets) if cargo_limpets is not None else None
            ratio = used / float(cap)
            prev_used = self._prev_cargo_used
            self._prev_cargo_used = used
            if prev_used is None:
                self._cargo_100_latched = (used >= cap)
                self._cargo_90_latched = (ratio >= CARGO_WARN_PCT)
            else:
                if ratio < CARGO_WARN_REARM_PCT:
                    self._cargo_90_latched = False
                if used < cap:
                    self._cargo_100_latched = False
                if used > prev_used and allow_speech:
                    if used >= cap and not self._cargo_100_latched:
                        self._cargo_100_latched = True
                        self._cargo_90_latched = True
                        base = t('화물칸 가득 참, {u}/{c}톤', 'Cargo hold full, {u} of {c} tonnes', u=used, c=cap)
                        if cargo_limpets is not None and cargo_limpets > 0:
                            base += t(' (림펫 {n}기 보유)', ' ({n} limpets in hold)', n=cargo_limpets)
                        alerts.append((base, 82, 'mining:cargo_full'))
                    elif ratio >= CARGO_WARN_PCT and not self._cargo_90_latched:
                        self._cargo_90_latched = True
                        pct_int = int(round(ratio * 100.0))
                        alerts.append((
                            t('화물칸 {p}% 참, {u}/{c}톤', 'Cargo hold {p}% full, {u} of {c} tonnes', p=pct_int, u=used, c=cap),
                            68,
                            'mining:cargo_90',
                        ))
        return ore_tonnes

    def _evaluate_threat_alerts(
        self,
        *,
        ts: float,
        ship_snap: Any,
        radar_snap: Any,
        ore_tonnes: int | None,
        mining_sonar_enabled: bool,
        allow_speech: bool,
        quiet: bool,
        alerts: list[tuple[str, int, str]],
    ) -> None:
        assist = getattr(ship_snap, 'assist', None) if ship_snap is not None else None
        scanned_now = bool(assist is not None and getattr(assist, 'is_being_scanned', False))
        if scanned_now and not self._prev_being_scanned:
            if allow_speech and (ts - self._last_scan_mono) >= self._scan_cooldown_s:
                self._prev_being_scanned = True
                self._last_scan_mono = ts
                if ore_tonnes is not None and ore_tonnes > 0:
                    alerts.append((
                        t(
                            '행성 고리 스캔 감지, 화물칸 광물 {ore}톤 보유 중, 해적 공격 주의',
                            'Scan detected in ring, carrying {ore} tonnes of ore, watch for pirates',
                            ore=ore_tonnes,
                        ),
                        85,
                        'mining:pirate_scan',
                    ))
                elif not quiet:
                    text = (
                        pick('행성 고리 스캔 감지, 보유 광물 없음', 'Scan detected in ring, no ore in cargo')
                        if ore_tonnes == 0
                        else pick('행성 고리 스캔 감지', 'Scan detected in ring')
                    )
                    alerts.append((text, 65, 'mining:pirate_scan'))
        elif not scanned_now:
            self._prev_being_scanned = False

        hostile_cnt, hostile_bearing, hostile_dist = nearest_hostile_summary(radar_snap)
        if hostile_cnt > 0:
            self._hostile_clear_since = None
            if not self._hostile_latched and allow_speech and (ts - self._last_hostile_mono) >= self._hostile_cooldown_s:
                self._hostile_latched = True
                self._last_hostile_mono = ts
                loc_bits = ' '.join(x for x in (hostile_bearing, hostile_dist) if x)
                if loc_bits:
                    text = t(
                        '행성 고리 적대 함선 {n}척 감지, 최근접 {loc}',
                        '{n_en} detected in ring, nearest {loc}',
                        n=hostile_cnt,
                        n_en=plural_en(hostile_cnt, 'hostile ship'),
                        loc=loc_bits,
                    )
                else:
                    text = t(
                        '행성 고리 적대 함선 {n}척 감지',
                        '{n_en} detected in ring',
                        n=hostile_cnt,
                        n_en=plural_en(hostile_cnt, 'hostile ship'),
                    )
                if mining_sonar_enabled:
                    text += pick(', 채굴 소나 일시 중지', ', mining sonar paused')
                alerts.append((text, CRITICAL, 'mining:ring_hostile'))
        elif self._hostile_latched:
            if self._hostile_clear_since is None:
                self._hostile_clear_since = ts
            elif (ts - self._hostile_clear_since) >= self._hostile_rearm_clear_s:
                self._hostile_latched = False
                self._hostile_clear_since = None

    def update(
        self,
        *,
        universe_snap: Any = None,
        universe_events: Sequence[Any] = (),
        ship_snap: Any = None,
        data_flow_snap: Any = None,
        radar_snap: Any = None,
        ref_frame: ReferenceFrame | None = None,
        hud_target_name: str | None = None,
        ship_computer_texts: Sequence[str] = (),
        in_game: bool = True,
        vehicle_ctx: str | None = 'ship',
        docked: bool = False,
        landed: bool = False,
        supercruise: bool = False,
        fsd_jump: bool = False,
        glide_mode: bool = False,
        gui_focus: int | None = 0,
        dashboard_open: bool = False,
        foreground: bool = True,
        mining_sonar_enabled: bool = False,
        verbosity: str = 'normal',
        now_mono: float | None = None,
    ) -> MiningMonitorOutput:
        """Advance mining state from pure in-memory snapshots and emit intervention alerts."""
        ts = float(now_mono) if now_mono is not None else float(self._clock())
        prev_hold = self._active_mining_id
        alerts: list[tuple[str, int, str]] = []
        consumed_dep_text = False
        quiet = (verbosity == 'quiet')

        flight_normal_ship = bool(
            in_game
            and vehicle_ctx == 'ship'
            and not docked
            and not landed
            and not supercruise
            and not fsd_jump
            and not glide_mode
        )
        if not flight_normal_ship:
            if self._in_ring or self._active_mining_id is not None or self._history:
                self._in_ring = False
                self._reset_ring_session()
            self._prev_refinery_jammed = False
            return MiningMonitorOutput(
                alerts=[],
                active_mining_persist_id=None,
                active_mining_changed=(prev_hold is not None),
                depleted_ids=frozenset(),
                consumed_depletion_text=False,
            )

        allow_speech = bool(gui_focus in (None, 0) and not dashboard_open and foreground)
        local = getattr(universe_snap, 'local', None) if universe_snap is not None else None
        in_ring_now = bool(local is not None and getattr(local, 'in_planetary_ring', False))
        ring_addr_now = int(getattr(local, 'ring_addr', 0) or 0) if local is not None else 0
        nearest_m_now = getattr(local, 'nearest_surface_m', None) if local is not None else None

        saw_entered_ev = False
        saw_left_ev = False
        ev_nearest_m = nearest_m_now
        for ev in universe_events or ():
            kind = getattr(ev, 'kind', '')
            if kind == 'entered_ring':
                saw_entered_ev = True
                payload = getattr(ev, 'payload', None)
                if isinstance(payload, dict) and payload.get('nearest_surface_m') is not None:
                    ev_nearest_m = payload.get('nearest_surface_m')
            elif kind == 'left_ring':
                saw_left_ev = True

        was_in_ring = self._in_ring
        if not in_ring_now and (was_in_ring or saw_left_ev):
            self._in_ring = False
            self._reset_ring_session()
            if was_in_ring and allow_speech and not quiet:
                alerts.append((pick('행성 고리 이탈', 'Left planetary ring'), 45, 'mining:left_ring'))
            return MiningMonitorOutput(
                alerts=alerts,
                active_mining_persist_id=None,
                active_mining_changed=(prev_hold is not None),
                depleted_ids=frozenset(),
                consumed_depletion_text=False,
            )

        if in_ring_now:
            if not was_in_ring:
                self._in_ring = True
                self._reset_ring_session()
                self._ring_addr = ring_addr_now
                if saw_entered_ev and allow_speech and not quiet:
                    dist_s = format_distance_m(ev_nearest_m)
                    if mining_sonar_enabled:
                        msg = (
                            t('행성 고리 진입, 채굴 소나 활성화, 최근접 {d}', 'Entered planetary ring, mining sonar active, nearest {d}', d=dist_s)
                            if dist_s
                            else pick('행성 고리 진입, 채굴 소나 활성화', 'Entered planetary ring, mining sonar active')
                        )
                    else:
                        msg = (
                            t('행성 고리 진입, 최근접 소행성 {d}', 'Entered planetary ring, nearest asteroid {d}', d=dist_s)
                            if dist_s
                            else pick('행성 고리 진입', 'Entered planetary ring')
                        )
                    alerts.append((msg, 55, 'mining:entered_ring'))
            elif ring_addr_now and self._ring_addr and ring_addr_now != self._ring_addr:
                self._reset_ring_session()
                self._ring_addr = ring_addr_now
            elif ring_addr_now and not self._ring_addr:
                self._ring_addr = ring_addr_now

        if not self._in_ring:
            return MiningMonitorOutput(
                alerts=alerts,
                active_mining_persist_id=None,
                active_mining_changed=(prev_hold is not None),
                depleted_ids=frozenset(),
                consumed_depletion_text=False,
            )

        asteroids: tuple[RingAsteroidView, ...] = tuple(getattr(local, 'asteroids', ()) or ()) if local is not None else ()
        asteroids_by_id = {r.persist_id: r for r in asteroids if getattr(r, 'persist_id', None) is not None}
        mining_view = getattr(ship_snap, 'mining', None) if ship_snap is not None else None
        raw_pids = getattr(mining_view, 'prospected_ids', ()) if mining_view is not None else ()
        prospected_set = {
            pid for pid in (raw_pids or ())
            if isinstance(pid, tuple) and len(pid) == 2 and type(pid[0]) is int and type(pid[1]) is int
        }
        ignored_keys = build_ignore_key_set(data_flow_snap)

        # Seed pre-existing prospected rocks silently on first tick after attach/ring-bootstrap.
        if not self._seeded_ring:
            self._seeded_ring = True
            for pid in prospected_set:
                rock = asteroids_by_id.get(pid)
                self._history[pid] = AsteroidHistoryEntry(
                    persist_id=pid,
                    prospected_mono=ts,
                    announced=True,
                    depleted=bool(rock is not None and getattr(rock, 'is_depleted', False)),
                    content_level=(getattr(rock, 'content_level', '') if (rock is not None and rock.is_prospected) else ''),
                    materials=(tuple(rock.materials) if (rock is not None and rock.is_prospected) else ()),
                    motherlode=(getattr(rock, 'motherlode', '') if (rock is not None and rock.is_prospected) else ''),
                    last_surface_m=(compute_rock_surface_m(rock, ref_frame) if rock is not None else None),
                )
            for rock in asteroids:
                if getattr(rock, 'is_prospected', False) and rock.persist_id not in self._history:
                    self._history[rock.persist_id] = AsteroidHistoryEntry(
                        persist_id=rock.persist_id,
                        prospected_mono=ts,
                        announced=True,
                        depleted=bool(getattr(rock, 'is_depleted', False)),
                        content_level=rock.content_level,
                        materials=tuple(rock.materials),
                        motherlode=rock.motherlode,
                        last_surface_m=compute_rock_surface_m(rock, ref_frame),
                    )
        else:
            for pid in prospected_set:
                if pid not in self._history:
                    self._history[pid] = AsteroidHistoryEntry(persist_id=pid, prospected_mono=ts, announced=False)
            for rock in asteroids:
                if not getattr(rock, 'is_prospected', False):
                    continue
                pid = rock.persist_id
                entry = self._history.get(pid)
                if entry is None:
                    entry = AsteroidHistoryEntry(persist_id=pid, prospected_mono=ts, announced=False)
                    self._history[pid] = entry
                surf_m = compute_rock_surface_m(rock, ref_frame)
                entry.last_surface_m = surf_m
                if rock.materials or rock.content_level or rock.motherlode:
                    entry.content_level = rock.content_level
                    entry.materials = tuple(rock.materials)
                    entry.motherlode = rock.motherlode
                if not entry.announced:
                    brief_text, has_wanted = format_prospected_asteroid_briefing(rock, ignored_keys=ignored_keys)
                    if brief_text:
                        entry.all_ignored = not has_wanted
                        if has_wanted and not entry.depleted and not rock.is_depleted:
                            if surf_m is not None and surf_m <= self._hold_max_range_m:
                                self._active_mining_id = pid
                        elif self._active_mining_id == pid:
                            self._active_mining_id = None
                        if allow_speech:
                            entry.announced = True
                            alerts.append((brief_text, FOCUS, f'mining:prospected:{rock.persist_key}'))
                        elif (ts - entry.prospected_mono) >= PROSPECT_DEFER_MAX_S:
                            entry.announced = True

        # Detect 0% depletion across pure in-memory signals (UniverseHub, ShipComputer, HUD target).
        for rock in asteroids:
            if getattr(rock, 'is_depleted', False):
                self._mark_depleted(
                    rock.persist_id,
                    now_mono=ts,
                    allow_speech=allow_speech,
                    mining_sonar_enabled=mining_sonar_enabled,
                    alerts=alerts,
                )

        if any(is_depletion_ship_computer_text(txt) for txt in (ship_computer_texts or ())):
            consumed_dep_text = True
            dep_pid = self._select_depletion_target(asteroids, ref_frame)
            self._mark_depleted(
                dep_pid,
                now_mono=ts,
                allow_speech=allow_speech,
                mining_sonar_enabled=mining_sonar_enabled,
                alerts=alerts,
            )

        rem_pct = parse_prospector_remaining_pct(hud_target_name)
        if rem_pct is not None:
            prev_rem = self._prev_prospector_rem_pct
            self._prev_prospector_rem_pct = rem_pct
            if prev_rem is not None and prev_rem > 0.0 and rem_pct <= 0.0:
                dep_pid = self._select_depletion_target(asteroids, ref_frame)
                self._mark_depleted(
                    dep_pid,
                    now_mono=ts,
                    allow_speech=allow_speech,
                    mining_sonar_enabled=mining_sonar_enabled,
                    alerts=alerts,
                )
        elif (
            (isinstance(hud_target_name, str) and hud_target_name.strip())
            or self._active_mining_id != prev_hold
        ):
            self._prev_prospector_rem_pct = None

        # Active Mining Aim Hold auto-release when departing > 600 m (or rock leaves local scan).
        if self._active_mining_id is not None:
            held_entry = self._history.get(self._active_mining_id)
            held_rock = asteroids_by_id.get(self._active_mining_id)
            should_release = False
            if held_entry is not None and held_entry.depleted:
                should_release = True
            elif held_rock is None:
                if asteroids:
                    should_release = True
            else:
                surf_m = compute_rock_surface_m(held_rock, ref_frame)
                if held_entry is not None:
                    held_entry.last_surface_m = surf_m
                if surf_m is not None and surf_m > self._hold_max_range_m:
                    should_release = True
            if should_release:
                self._active_mining_id = None
                if mining_sonar_enabled and allow_speech and not quiet and not (held_entry is not None and held_entry.depleted):
                    alerts.append((
                        pick(
                            '채굴 소행성 이탈, 다음 미탐사 소행성으로 전환합니다',
                            'Left mining asteroid, switching to next unprospected asteroid',
                        ),
                        50,
                        'mining:hold_released',
                    ))

        # Refinery jam intervention alert.
        refinery = getattr(data_flow_snap, 'refinery', None) if data_flow_snap is not None else None
        if refinery is not None and getattr(refinery, 'installed', False):
            jammed_now = bool(getattr(refinery, 'is_jammed', False))
            if jammed_now and not self._prev_refinery_jammed:
                if allow_speech and (ts - self._last_refinery_jam_mono) >= self._refinery_jam_cooldown_s:
                    self._prev_refinery_jammed = True
                    self._last_refinery_jam_mono = ts
                    alerts.append((format_refinery_jam_alert(refinery), WARNING, 'mining:refinery_jammed'))
            elif not jammed_now:
                self._prev_refinery_jammed = False

        ore_tonnes = self._evaluate_limpet_and_cargo_alerts(
            ts=ts,
            mining_view=mining_view,
            ship_snap=ship_snap,
            data_flow_snap=data_flow_snap,
            allow_speech=allow_speech,
            quiet=quiet,
            alerts=alerts,
        )
        self._evaluate_threat_alerts(
            ts=ts,
            ship_snap=ship_snap,
            radar_snap=radar_snap,
            ore_tonnes=ore_tonnes,
            mining_sonar_enabled=mining_sonar_enabled,
            allow_speech=allow_speech,
            quiet=quiet,
            alerts=alerts,
        )

        return MiningMonitorOutput(
            alerts=alerts,
            active_mining_persist_id=self._active_mining_id,
            active_mining_changed=(self._active_mining_id != prev_hold),
            depleted_ids=self.depleted_ids(),
            consumed_depletion_text=consumed_dep_text,
        )

    def format_mining_status(
        self,
        *,
        universe_snap: Any = None,
        ship_snap: Any = None,
        data_flow_snap: Any = None,
        ref_frame: ReferenceFrame | None = None,
        hud_target_name: str | None = None,
    ) -> str:
        """Format full on-demand KO/EN mining, refinery, limpet, and cargo status (Left Alt+K)."""
        return format_mining_status(
            universe_snap=universe_snap,
            ship_snap=ship_snap,
            data_flow_snap=data_flow_snap,
            ref_frame=ref_frame,
            hud_target_name=hud_target_name,
            active_mining_id=self._active_mining_id,
            depleted_ids=self.depleted_ids(),
            visited_count=self.visited_count(),
            depleted_count=self.depleted_count(),
        )
