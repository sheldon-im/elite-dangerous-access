"""Read-only state views over observations already accepted by the engine.

Queries never refresh evidence. ``context`` is a list filter, not an assertion
about the game. Native publication is private to the engine's enrolled producer
gate. Journal facts also have a short TTL: a transition record does not prove
ongoing continuity with the current game world or that its writer remains alive.
"""
from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
import math
from typing import Any, Callable

from .eddn_schemas import is_finite_star_pos
from .i18n import is_korean, pick
from .official_data import OfficialOrigin
from .protocol import Observation, SemanticState
from .state_catalog_body import apply_journal_location_body, apply_status_location_body
from .state_catalog_helpers import (
    _canonical_digest,
    _flags,
    _is_immutable,
    _number,
    _parse_ts,
    _safe_copy,
    _stamp,
    _text,
)


CONTEXTS = frozenset({'general', 'menu', 'ship', 'fighter', 'srv', 'on_foot'})
VEHICLES = ('ship', 'fighter', 'srv')
SHIPS = ('ship', 'fighter')
_UNSET = object()


@dataclass(frozen=True)
class StateDefinition:
    id: str
    label_ko: str
    label_en: str
    unit_ko: str | None = None
    unit_en: str | None = None
    contexts: tuple[str, ...] = ('general',)
    policy: str = 'snapshot_ttl'

    @property
    def label(self) -> str:
        return pick(self.label_ko, self.label_en)

    @property
    def unit(self) -> str | None:
        return self.unit_ko if is_korean() else self.unit_en


_DEFS = [
    StateDefinition('context.vehicle', '탑승 상태', 'Vehicle'),
    # Known research targets with no trusted continuous-value producer yet.
    # Warning/boolean flags must never populate these numerical states.
    StateDefinition('flight.speed', '이동 속도', 'Speed', contexts=VEHICLES),
    StateDefinition('controls.throttle', '스로틀 명령', 'Throttle', contexts=SHIPS),
    StateDefinition('vehicle.heat', '기체 열 수준', 'Heat', contexts=VEHICLES),
    StateDefinition('vehicle.shield', '보호막 잔량', 'Shields', contexts=VEHICLES),
    StateDefinition('vehicle.hull', '선체 잔량', 'Hull', contexts=VEHICLES),
    StateDefinition('menu.focus', '현재 메뉴 항목', 'Current menu item', contexts=('menu',), policy='native_lifetime'),
    StateDefinition('navigation.gui_focus', '패널 범주', 'Active panel'),
    StateDefinition('vehicle.docked', '도킹 상태', 'Docked'),
    StateDefinition('vehicle.landed', '착륙 상태', 'Landed'),
    StateDefinition('vehicle.shields_up', '보호막 활성', 'Shields up', contexts=VEHICLES),
    StateDefinition('vehicle.in_wing', '윙 편대 합류', 'In wing', contexts=VEHICLES),
    StateDefinition('flight.supercruise', '슈퍼크루즈', 'Supercruise'),
    StateDefinition('flight.fsd_jump', 'FSD 도약 중', 'FSD jumping'),
    StateDefinition('flight.mass_locked', 'FSD 질량 잠금', 'Mass locked', contexts=SHIPS),
    StateDefinition('flight.fsd_charging', 'FSD 충전 중', 'FSD charging', contexts=SHIPS),
    StateDefinition('flight.fsd_hyperdrive_charging', '하이퍼스페이스 충전 중', 'Hyperspace charging', contexts=SHIPS),
    StateDefinition('flight.fsd_cooldown', 'FSD 냉각 중', 'FSD cooldown', contexts=SHIPS),
    StateDefinition('flight.scooping_fuel', '연료 스쿠핑', 'Fuel scooping', contexts=SHIPS),
    StateDefinition('flight.glide_mode', '글라이드 모드', 'Glide mode', contexts=SHIPS),
    StateDefinition('flight.supercruise_overcharge', '슈퍼크루즈 과충전', 'Supercruise Overcharge', contexts=SHIPS),
    StateDefinition('flight.supercruise_assist', '슈퍼크루즈 어시스트', 'Supercruise Assist', contexts=SHIPS),
    StateDefinition('ship.npc_crew_active', 'NPC 크루 탑승', 'NPC crew active', contexts=SHIPS),
    StateDefinition('context.in_operation', '오퍼레이션 모드', 'In operation'),
    StateDefinition('controls.landing_gear', '착륙 장치', 'Landing gear', contexts=SHIPS),
    StateDefinition('controls.flight_assist', '비행 보조', 'Flight assist', contexts=SHIPS),
    StateDefinition('controls.hardpoints', '하드포인트', 'Hardpoints', contexts=SHIPS),
    StateDefinition('controls.cargo_scoop', '화물 스쿠프', 'Cargo scoop', contexts=VEHICLES),
    StateDefinition('controls.lights', '함선 라이트', 'Ship lights', contexts=VEHICLES),
    StateDefinition('controls.night_vision', '야간 투시', 'Night vision', contexts=VEHICLES),
    StateDefinition('controls.silent_running', '사일런트 러닝', 'Silent running', contexts=SHIPS),
    StateDefinition('controls.hud_analysis_mode', 'HUD 분석 모드', 'HUD Analysis mode', contexts=VEHICLES),
    StateDefinition('controls.srv_handbrake', 'SRV 수동 브레이크', 'SRV handbrake', contexts=('srv',)),
    StateDefinition('controls.srv_turret', 'SRV 포탑 시점', 'SRV turret', contexts=('srv',)),
    StateDefinition('controls.srv_turret_retracted', 'SRV 포탑 수납', 'SRV turret retracted', contexts=('srv',)),
    StateDefinition('controls.srv_drive_assist', 'SRV 주행 보조', 'SRV drive assist', contexts=('srv',)),
    StateDefinition('controls.srv_high_beam', 'SRV 상향등', 'SRV high beam', contexts=('srv',)),
    StateDefinition('controls.pips', '전력 배분', 'Power distribution', contexts=VEHICLES),
    StateDefinition('controls.fire_group', '사격 그룹', 'Fire group', contexts=VEHICLES),
    StateDefinition('fuel.main', '주 연료', 'Main fuel', '톤', 'tons', VEHICLES),
    StateDefinition('fuel.reservoir', '보조 연료', 'Reservoir fuel', '톤', 'tons', VEHICLES),
    StateDefinition('cargo.mass', '화물', 'Cargo', '톤', 'tons', VEHICLES),
    StateDefinition('commander.balance', '보유 크레딧', 'Balance', '크레딧', 'credits'),
    StateDefinition('commander.legal_state', '법적 상태', 'Legal state'),
    StateDefinition('suit.oxygen', '산소', 'Oxygen', '퍼센트', '%', ('on_foot',)),
    StateDefinition('suit.health', '체력', 'Health', '퍼센트', '%', ('on_foot',)),
    StateDefinition('location.body', '천체', 'Body'),
    StateDefinition('navigation.destination', '목적지', 'Destination'),
    StateDefinition('position.heading', '방위', 'Heading', '도', 'degrees'),
    StateDefinition('position.latitude', '위도', 'Latitude', '도', 'degrees'),
    StateDefinition('position.longitude', '경도', 'Longitude', '도', 'degrees'),
    StateDefinition('position.altitude', '고도', 'Altitude', '미터', 'm'),
    StateDefinition('position.altitude_mean_radius', '평균 반지름 기준 고도', 'Altitude from mean radius'),
    StateDefinition('position.planet_radius', '행성 반지름', 'Planet radius', '미터', 'm'),
    StateDefinition('position.gravity', '중력', 'Gravity', 'G', 'G'),
    StateDefinition('location.system', '성계', 'System', policy='journal_transition_ttl'),
    StateDefinition('location.star_pos', '성계 좌표', 'System Coordinates', policy='journal_transition_ttl'),
    StateDefinition('location.station', '정거장', 'Station', policy='journal_transition_ttl'),
    StateDefinition('location.star_class', '주 항성형', 'Primary star class', policy='journal_transition_ttl'),
    StateDefinition('location.system_security', '성계 보안', 'System security', policy='journal_transition_ttl'),
    StateDefinition('location.system_allegiance', '성계 세력', 'System allegiance', policy='journal_transition_ttl'),
    StateDefinition('location.system_economy', '성계 경제', 'System economy', policy='journal_transition_ttl'),
    StateDefinition('location.system_population', '성계 인구', 'System population', policy='journal_transition_ttl'),
    StateDefinition('ship.model', '함선 기종', 'Ship model', contexts=SHIPS, policy='journal_transition_ttl'),
    StateDefinition('ship.name', '함선 이름', 'Ship name', contexts=SHIPS, policy='journal_transition_ttl'),
    StateDefinition('ship.fuel_capacity', '최대 연료 용량', 'Fuel capacity', '톤', 'tons', SHIPS, policy='journal_transition_ttl'),
    StateDefinition('ship.cargo_capacity', '최대 화물 용량', 'Cargo capacity', '톤', 'tons', SHIPS, policy='journal_transition_ttl'),
    StateDefinition('navigation.next_jump_system', '다음 도약 성계', 'Next jump system', contexts=SHIPS, policy='journal_transition_ttl'),
    StateDefinition('navigation.next_jump_star_class', '다음 항성 등급', 'Next star class', contexts=SHIPS, policy='journal_transition_ttl'),
    StateDefinition('navigation.remaining_jumps', '남은 도약 횟수', 'Remaining jumps', '회', 'jumps', SHIPS, policy='journal_transition_ttl'),
    StateDefinition('docking.status', '도킹 절차', 'Docking status', contexts=SHIPS, policy='journal_transition_ttl'),
    StateDefinition('docking.pad', '배정 착륙 패드', 'Landing pad', '번', None, SHIPS, policy='journal_transition_ttl'),
    StateDefinition('docking.denied_reason', '도킹 거부 사유', 'Docking denied reason', contexts=SHIPS, policy='journal_transition_ttl'),
    StateDefinition('target.locked', '표적 잠금', 'Target locked', contexts=VEHICLES, policy='journal_transition_ttl'),
    StateDefinition('target.ship', '표적 함선', 'Target ship', contexts=VEHICLES, policy='journal_transition_ttl'),
    StateDefinition('target.pilot', '표적 파일럿', 'Target pilot', contexts=VEHICLES, policy='journal_transition_ttl'),
    StateDefinition('target.legal_status', '표적 수배 상태', 'Target legal status', contexts=VEHICLES, policy='journal_transition_ttl'),
    StateDefinition('target.shield_percent', '표적 보호막', 'Target shields', '퍼센트', '%', VEHICLES, policy='journal_transition_ttl'),
    StateDefinition('target.hull_percent', '표적 선체', 'Target hull', '퍼센트', '%', VEHICLES, policy='journal_transition_ttl'),
    StateDefinition('target.subsystem', '표적 서브시스템', 'Target subsystem', contexts=VEHICLES, policy='journal_transition_ttl'),
    StateDefinition('target.subsystem_health', '서브시스템 잔량', 'Subsystem health', '퍼센트', '%', VEHICLES, policy='journal_transition_ttl'),
    StateDefinition('comms.last_message', '최근 통신', 'Last comms message', policy='journal_transition_ttl'),
]
for key, label_ko, label_en in [
    ('low_fuel', '연료 부족', 'Low fuel'),
    ('overheating', '과열', 'Overheating'),
    ('danger', '위험 상태', 'In danger'),
    ('interdicted', '인터딕션', 'Interdicted'),
]:
    _DEFS.append(StateDefinition('warning.' + key, label_ko, label_en))
for key, label_ko, label_en in [
    ('low_oxygen', '산소 부족', 'Low oxygen'),
    ('low_health', '체력 낮음', 'Low health'),
    ('very_cold', '매우 추운 환경', 'Very cold'),
    ('very_hot', '매우 뜨거운 환경', 'Very hot'),
]:
    _DEFS.append(StateDefinition('warning.' + key, label_ko, label_en, contexts=('on_foot',)))
DEFINITIONS = {item.id: item for item in _DEFS}


@dataclass(frozen=True)
class StateEvidence:
    source: str
    value: Any
    source_timestamp: str
    received_timestamp: str
    build_id: str
    session_id: str
    seq: int
    context: str | None
    expires_at: str | None
    policy: str
    reason: str | None = None
    invalidated: bool = False
    generation: int | None = None
    origin: OfficialOrigin | None = None
    ingress_timestamp: str | None = None
    receipt_basis: str = 'legacy_ingress_only'


@dataclass(frozen=True)
class StateEntry:
    id: str
    label: str
    value: Any
    unit: str | None
    contexts: tuple[str, ...]
    context: str | None
    status: str
    source: str | None
    source_timestamp: str | None
    received_timestamp: str | None
    expires_at: str | None
    evidence: tuple[StateEvidence, ...]
    reason: str | None
    revision: int

    @property
    def freshness(self) -> str:
        return self.status

    def to_dict(self) -> dict:
        return asdict(self)


def state_entry_primary_invalidated(entry: StateEntry | None) -> bool:
    """Return True when *entry*'s active/primary evidence source is invalidated.

    A ``current`` entry always has at least one live, non-invalidated source, so an
    invalidated peer source (e.g. ``journal`` after rotation while ``status`` remains
    current) never masks it. For non-current entries, invalidation is checked only on
    evidence matching ``entry.source`` (falling back to all evidence if ``entry.source``
    is absent or matches no evidence records).
    """
    if entry is None or entry.status == 'current':
        return False
    evidence = getattr(entry, 'evidence', ()) or ()
    entry_source = getattr(entry, 'source', None)
    primary = (
        [ev for ev in evidence if getattr(ev, 'source', None) == entry_source]
        if entry_source is not None
        else []
    )
    checked = primary or evidence
    return any(getattr(ev, 'invalidated', False) for ev in checked)


def state_entry_is_valid(entry: StateEntry | None) -> bool:
    """Return True when *entry* is ``current`` or a non-invalidated ``last_known`` value."""
    if entry is None or entry.status not in {'current', 'last_known'}:
        return False
    if entry.status == 'current':
        return True
    return not state_entry_primary_invalidated(entry)


def state_entry_value(entry: StateEntry | None) -> Any:
    """Return ``entry.value`` when *entry* is valid (current or non-invalidated last_known), else None."""
    return entry.value if state_entry_is_valid(entry) else None


_STATUS_FLAG_BITS: tuple[tuple[str, int], ...] = (
    ('vehicle.docked', 0),
    ('vehicle.landed', 1),
    ('vehicle.shields_up', 3),
    ('vehicle.in_wing', 7),
    ('flight.supercruise', 4),
    ('flight.scooping_fuel', 11),
    ('flight.fsd_jump', 30),
    ('flight.mass_locked', 16),
    ('flight.fsd_charging', 17),
    ('flight.fsd_cooldown', 18),
    ('controls.landing_gear', 2),
    ('controls.flight_assist', 5),
    ('controls.hardpoints', 6),
    ('controls.lights', 8),
    ('controls.cargo_scoop', 9),
    ('controls.silent_running', 10),
    ('controls.srv_handbrake', 12),
    ('controls.srv_turret', 13),
    ('controls.srv_turret_retracted', 14),
    ('controls.srv_drive_assist', 15),
    ('controls.hud_analysis_mode', 27),
    ('controls.night_vision', 28),
    ('controls.srv_high_beam', 31),
    ('warning.low_fuel', 19),
    ('warning.overheating', 20),
    ('warning.danger', 22),
    ('warning.interdicted', 23),
)
_STATUS_FLAGS2_WARNINGS: tuple[tuple[str, int], ...] = (
    ('warning.low_oxygen', 6),
    ('warning.low_health', 7),
    ('warning.very_cold', 10),
    ('warning.very_hot', 11),
)
_STATUS_SUIT_FIELDS: tuple[tuple[str, str], ...] = (
    ('suit.oxygen', 'Oxygen'),
    ('suit.health', 'Health'),
)
_STATUS_POSITION_FIELDS: tuple[tuple[str, str, float | None, float | None], ...] = (
    ('position.heading', 'Heading', 0, 360),
    ('position.latitude', 'Latitude', -90, 90),
    ('position.longitude', 'Longitude', -180, 180),
    ('position.altitude', 'Altitude', None, None),
    ('position.planet_radius', 'PlanetRadius', 1.0, None),
    ('position.gravity', 'Gravity', 0, None),
)
_VEHICLE_CONTEXT_BITS: tuple[tuple[int, str], ...] = (
    (24, 'ship'),
    (25, 'fighter'),
    (26, 'srv'),
)


def _copy_evidence(evidence: tuple[StateEvidence, ...]) -> tuple[StateEvidence, ...]:
    if not evidence or all(_is_immutable(e.value) for e in evidence):
        return evidence
    return tuple(
        e if _is_immutable(e.value) else replace(e, value=copy.deepcopy(e.value))
        for e in evidence
    )


class StateCatalog:
    def __init__(self, build_id: str | None, session_id: str | None, *,
                 now: Callable[[], datetime], max_age_seconds: float, live: bool = True,
                 official_clock_offset: Callable[[], float] | None = None):
        self.build_id, self.session_id = build_id, session_id
        self._now, self.max_age_seconds = now, max_age_seconds
        self._official_clock_offset = official_clock_offset
        self._official_receipt_basis = 'typed_reader' if live else 'recorded_reader'
        self._values: dict[str, dict[str, StateEvidence]] = {}
        self._status_digest: str | None = None
        self.revision = 0

    def _source_local_time(self, source: str, timestamp: str) -> datetime:
        parsed = _parse_ts(timestamp)
        if source in {'status', 'journal'} and self._official_clock_offset is not None:
            offset = self._official_clock_offset()
            if isinstance(offset, (int, float)) and not isinstance(offset, bool) and math.isfinite(offset) and abs(offset) <= 120.0:
                if offset:
                    return parsed - timedelta(seconds=float(offset))
        return parsed

    def _identity(self, obs: Observation) -> None:
        if ((self.build_id is not None and obs.build_id != self.build_id)
                or (self.session_id is not None and obs.session_id != self.session_id)):
            raise ValueError('catalog_session_or_build_mismatch')
        self.build_id, self.session_id = obs.build_id, obs.session_id

    def _put(self, key, value, obs, *, context=None, policy='snapshot_ttl', reason=None,
             generation=None, origin: OfficialOrigin | None = None,
             _source_time: str | None = None, _received: str | None = None,
             _expires: str | None | object = _UNSET, _receipt_basis: str | None = None):
        source_time = _source_time if _source_time is not None else (
            obs.payload['timestamp'] if obs.source in {'status', 'journal'} else obs.observed_at
        )
        received = _received if _received is not None else (
            origin.read_completed_at if origin is not None else obs.observed_at
        )
        if _expires is not _UNSET:
            expires = _expires
        else:
            earliest = min(self._source_local_time(obs.source, source_time), _parse_ts(received), _parse_ts(obs.observed_at))
            expires = _stamp(earliest + timedelta(seconds=self.max_age_seconds))
        receipt_basis = _receipt_basis if _receipt_basis is not None else (
            self._official_receipt_basis if origin is not None else (
                'legacy_ingress_only' if obs.source in {'status', 'journal'} else 'host_ingress'
            )
        )
        item = StateEvidence(obs.source, _safe_copy(value), source_time, received,
            obs.build_id, obs.session_id, obs.seq, context, expires, policy, reason,
            generation=generation, origin=origin, ingress_timestamp=obs.observed_at,
            receipt_basis=receipt_basis)
        self._values.setdefault(key, {})[obs.source] = item

    def _accept_status(self, obs: Observation, *, origin: OfficialOrigin | None = None,
                       precomputed_digest: str | None = None) -> bool:
        if obs.source != 'status' or obs.kind != 'Status' or obs.payload.get('event') != 'Status':
            raise ValueError('not_official_status')
        self._identity(obs)
        data = obs.payload
        digest = (
            precomputed_digest
            or (origin.canonical_payload_sha256 if origin is not None else None)
            or _canonical_digest(data)
        )
        if digest == self._status_digest:
            return False
        self._status_digest = digest
        source_time = data['timestamp']
        received = origin.read_completed_at if origin is not None else obs.observed_at
        earliest = min(self._source_local_time('status', source_time), _parse_ts(received), _parse_ts(obs.observed_at))
        expires = _stamp(earliest + timedelta(seconds=self.max_age_seconds))
        receipt_basis = self._official_receipt_basis if origin is not None else 'legacy_ingress_only'
        flags, flags2 = _flags(data.get('Flags')), _flags(data.get('Flags2'))
        contexts = [name for bit, name in _VEHICLE_CONTEXT_BITS
                    if flags is not None and flags & (1 << bit)]
        if flags2 is not None and flags2 & 1:
            contexts.append('on_foot')
        context = contexts[0] if len(contexts) == 1 else 'conflict' if contexts else None
        def put(key, value, reason=None):
            self._put(key, value, obs, context=context, origin=origin,
                      reason=reason or ('missing_or_invalid' if value is None else None),
                      _source_time=source_time, _received=received,
                      _expires=expires, _receipt_basis=receipt_basis)
        put('context.vehicle', context if context != 'conflict' else tuple(contexts),
            'context_conflict' if context == 'conflict' else None)
        gui = data.get('GuiFocus')
        put('navigation.gui_focus', gui if type(gui) is int and 0 <= gui <= 11 else None)
        for key, bit in _STATUS_FLAG_BITS:
            value = bool(flags & (1 << bit)) if flags is not None else None
            if key == 'controls.flight_assist' and value is not None:
                value = not value
            put(key, value)
        put('flight.glide_mode', bool(flags2 & (1 << 12)) if flags2 is not None else None)
        put('flight.fsd_hyperdrive_charging', bool(flags2 & (1 << 19)) if flags2 is not None else None)
        put('flight.supercruise_overcharge', bool(flags2 & (1 << 20)) if flags2 is not None else None)
        put('flight.supercruise_assist', bool(flags2 & (1 << 21)) if flags2 is not None else None)
        put('ship.npc_crew_active', bool(flags2 & (1 << 22)) if flags2 is not None else None)
        put('context.in_operation', bool(flags2 & (1 << 23)) if flags2 is not None else None)
        for key, bit in _STATUS_FLAGS2_WARNINGS:
            put(key, bool(flags2 & (1 << bit)) if flags2 is not None else None)
        pips = data.get('Pips')
        put('controls.pips', tuple(v / 2 for v in pips) if isinstance(pips, list)
            and len(pips) == 3 and all(type(v) is int and 0 <= v <= 8 for v in pips) else None)
        put('controls.fire_group', _flags(data.get('FireGroup')))
        fuel = data.get('Fuel')
        put('fuel.main', _number(fuel.get('FuelMain'), 0) if isinstance(fuel, dict) else None)
        put('fuel.reservoir', _number(fuel.get('FuelReservoir'), 0) if isinstance(fuel, dict) else None)
        put('cargo.mass', _number(data.get('Cargo'), 0))
        bal = _number(data.get('Balance'), 0)
        put('commander.balance', bal)
        if bal is not None:
            existing_journal = self._values.get('commander.balance', {}).get('journal')
            if (existing_journal is None
                    or existing_journal.value is None
                    or existing_journal.invalidated
                    or _parse_ts(source_time) >= _parse_ts(existing_journal.source_timestamp)):
                # Status.json Balance supersedes the one-shot login Credits from LoadGame.
                self._values.get('commander.balance', {}).pop('journal', None)
        put('commander.legal_state', _text(data.get('LegalState')))
        for key, field in _STATUS_SUIT_FIELDS:
            value = _number(data.get(field), 0, 1)
            put(key, value * 100 if value is not None else None)
        apply_status_location_body(self._values, data, source_time, put)
        destination = data.get('Destination')
        put('navigation.destination', (_text(destination.get('Name_Localised')) or _text(destination.get('Name'))) if isinstance(destination, dict) else None)
        position_valid = flags is not None and bool(flags & (1 << 21))
        for key, field, low, high in _STATUS_POSITION_FIELDS:
            put(key, _number(data.get(field), low, high) if position_valid else None,
                'not_applicable' if flags is not None and not position_valid else None)
        put('position.altitude_mean_radius', bool(flags & (1 << 29)) if position_valid else None,
            'not_applicable' if flags is not None and not position_valid else None)
        self.revision += 1
        return True

    def _accept_journal(self, obs: Observation, *, origin: OfficialOrigin | None = None) -> bool:
        if obs.source != 'journal' or obs.kind != obs.payload.get('event'):
            raise ValueError('not_official_journal')
        self._identity(obs)
        data, event = obs.payload, obs.kind
        updates = {}
        journal_context = None
        if event in {'LoadGame', 'Died', 'Resurrect'}:
            updates = {key: None for key in ('location.system', 'location.star_pos', 'location.station', 'vehicle.docked',
                                             'location.star_class', 'location.system_security',
                                             'location.system_allegiance', 'location.system_economy',
                                             'location.system_population',
                                             'docking.status', 'docking.pad', 'docking.denied_reason',
                                             'target.locked', 'target.ship', 'target.pilot',
                                             'target.legal_status', 'target.shield_percent',
                                             'target.hull_percent', 'target.subsystem', 'target.subsystem_health')}
            if event == 'LoadGame':
                ship_model = _text(data.get('Ship_Localised')) or _text(data.get('Ship'))
                ship_name = _text(data.get('ShipName'))
                if ship_model:
                    updates['ship.model'] = ship_model
                    journal_context = 'ship'
                if ship_name:
                    updates['ship.name'] = ship_name
                    journal_context = 'ship'
                bal = _number(data.get('Credits'), 0)
                if bal is not None:
                    existing_status = self._values.get('commander.balance', {}).get('status')
                    status_is_newer = (
                        existing_status is not None
                        and existing_status.value is not None
                        and not existing_status.invalidated
                        and _parse_ts(existing_status.source_timestamp) > _parse_ts(data['timestamp'])
                    )
                    if not status_is_newer:
                        updates['commander.balance'] = bal
                        self._values.get('commander.balance', {}).pop('status', None)
        elif event == 'Loadout':
            journal_context = 'ship'
            hull_raw = data.get('HullHealth')
            hull_pct = _number(hull_raw * 100.0, 0, 100) if type(hull_raw) in (int, float) else None
            updates = {
                'ship.model': _text(data.get('Ship_Localised')) or _text(data.get('Ship')),
                'ship.name': _text(data.get('ShipName')),
                'ship.cargo_capacity': _number(data.get('CargoCapacity'), 0),
                'ship.fuel_capacity': (_number(data['FuelCapacity'].get('Main'), 0)
                                       if isinstance(data.get('FuelCapacity'), dict) else None),
            }
            if hull_pct is not None:
                updates['vehicle.hull'] = round(hull_pct, 1)
        elif event in {'Embark', 'Disembark'}:
            updates = {'vehicle.docked': None, 'location.station': None}
        elif event == 'Undocked':
            journal_context = 'ship'
            updates = {'vehicle.docked': False, 'location.station': None,
                       'docking.status': 'undocked', 'docking.pad': None, 'docking.denied_reason': None}
        elif event == 'Docked':
            journal_context = 'ship'
            updates = {'vehicle.docked': True, 'location.station': _text(data.get('StationName')),
                       'location.system': _text(data.get('StarSystem')),
                       'docking.status': 'docked', 'docking.pad': None, 'docking.denied_reason': None}
        elif event == 'DockingRequested':
            journal_context = 'ship'
            updates = {'docking.status': 'requested', 'docking.denied_reason': None}
        elif event == 'DockingGranted':
            journal_context = 'ship'
            pad = data.get('LandingPad')
            updates = {'docking.status': 'granted',
                       'docking.pad': pad if type(pad) is int and pad >= 0 else None,
                       'docking.denied_reason': None}
        elif event == 'DockingDenied':
            journal_context = 'ship'
            updates = {'docking.status': 'denied', 'docking.pad': None,
                       'docking.denied_reason': _text(data.get('Reason'))}
        elif event in {'DockingCancelled', 'DockingTimeout'}:
            journal_context = 'ship'
            updates = {'docking.status': 'cancelled' if event == 'DockingCancelled' else 'timeout',
                       'docking.pad': None}
        elif event == 'Location':
            from .system_overview import extract_system_overview_fields
            spos_raw = data.get('StarPos')
            updates = {'location.system': _text(data.get('StarSystem')),
                       'vehicle.docked': data.get('Docked') if type(data.get('Docked')) is bool else None,
                       'location.station': _text(data.get('StationName')) if data.get('Docked') is True else None,
                       'location.star_class': None, 'location.system_security': None,
                       'location.system_allegiance': None, 'location.system_economy': None,
                       'location.system_population': None}
            updates.update(extract_system_overview_fields(data))
            if is_finite_star_pos(spos_raw):
                updates['location.star_pos'] = (float(spos_raw[0]), float(spos_raw[1]), float(spos_raw[2]))
        elif event == 'FSDTarget':
            journal_context = 'ship'
            rem = data.get('RemainingJumpsInRoute')
            updates = {
                'navigation.next_jump_system': _text(data.get('Name')),
                'navigation.next_jump_star_class': _text(data.get('StarClass')),
                'navigation.remaining_jumps': rem if type(rem) is int and rem >= 0 else None,
            }
        elif event in {'FSDJump', 'CarrierJump'}:
            from .system_overview import extract_system_overview_fields, resolve_arrival_star_class
            journal_context = 'ship'
            p_sys = self._values.get('navigation.next_jump_system', {}).get('journal')
            p_cls = self._values.get('navigation.next_jump_star_class', {}).get('journal')
            pending_jump = (
                (p_sys.value.strip(), p_cls.value.strip())
                if (p_sys and p_cls and not p_sys.invalidated and not p_cls.invalidated
                    and isinstance(p_sys.value, str) and isinstance(p_cls.value, str))
                else None
            )
            spos_raw = data.get('StarPos')
            updates = {'location.system': _text(data.get('StarSystem')),
                       'location.station': None, 'vehicle.docked': None,
                       'location.star_class': None, 'location.system_security': None,
                       'location.system_allegiance': None, 'location.system_economy': None,
                       'location.system_population': None,
                       'navigation.next_jump_system': None, 'navigation.next_jump_star_class': None}
            updates.update(extract_system_overview_fields(data))
            if updates.get('location.star_class') is None:
                promoted = resolve_arrival_star_class(data, pending_jump)
                if promoted:
                    updates['location.star_class'] = promoted
            if is_finite_star_pos(spos_raw):
                updates['location.star_pos'] = (float(spos_raw[0]), float(spos_raw[1]), float(spos_raw[2]))
        elif event == 'StartJump' and data.get('JumpType') == 'Hyperspace':
            journal_context = 'ship'
            updates = {'location.system': None, 'location.star_pos': None,
                       'location.station': None, 'vehicle.docked': None,
                       'location.star_class': None, 'location.system_security': None,
                       'location.system_allegiance': None, 'location.system_economy': None,
                       'location.system_population': None,
                       'navigation.next_jump_system': _text(data.get('StarSystem')),
                       'navigation.next_jump_star_class': _text(data.get('StarClass'))}
        elif event == 'ShipTargeted':
            journal_context = self._context() if self._context() in VEHICLES else 'ship'
            locked = data.get('TargetLocked') is True
            if not locked:
                updates = {
                    'target.locked': False, 'target.ship': None, 'target.pilot': None,
                    'target.legal_status': None, 'target.shield_percent': None,
                    'target.hull_percent': None, 'target.subsystem': None, 'target.subsystem_health': None,
                }
            else:
                updates = {
                    'target.locked': True,
                    'target.ship': _text(data.get('Ship_Localised')) or _text(data.get('Ship')),
                    'target.pilot': _text(data.get('PilotName_Localised')) or _text(data.get('PilotName')),
                    'target.legal_status': _text(data.get('LegalStatus')),
                    'target.shield_percent': _number(data.get('ShieldHealth'), 0, 100),
                    'target.hull_percent': _number(data.get('HullHealth'), 0, 100),
                    'target.subsystem': _text(data.get('Subsystem_Localised')) or _text(data.get('Subsystem')),
                    'target.subsystem_health': _number(data.get('SubsystemHealth'), 0, 100),
                }
        elif event == 'HullDamage':
            if data.get('PlayerPilot') is not False:
                hull_raw = data.get('Health')
                if type(hull_raw) in (int, float) and 0.0 <= float(hull_raw) <= 1.0:
                    journal_context = self._context() if self._context() in VEHICLES else 'ship'
                    updates = {'vehicle.hull': round(float(hull_raw) * 100.0, 1)}
        elif event == 'ReceiveText':
            msg = _text(data.get('Message_Localised')) or _text(data.get('Message'))
            sender = _text(data.get('From_Localised')) or _text(data.get('From'))
            if msg:
                updates = {'comms.last_message': f'{sender}: {msg}' if sender else msg}
        journal_context = apply_journal_location_body(
            self._values, event, data, updates, journal_context,
        )
        if updates:
            source_time = data['timestamp']
            received = origin.read_completed_at if origin is not None else obs.observed_at
            earliest = min(self._source_local_time('journal', source_time), _parse_ts(received), _parse_ts(obs.observed_at))
            expires = _stamp(earliest + timedelta(seconds=self.max_age_seconds))
            receipt_basis = self._official_receipt_basis if origin is not None else 'legacy_ingress_only'
            for key, value in updates.items():
                durable_body = (key == 'location.body' and value is not None)
                self._put(
                    key,
                    value,
                    obs,
                    context=journal_context,
                    policy='journal_state' if durable_body else 'journal_transition_ttl',
                    reason='explicit_transition_unavailable' if value is None else None,
                    origin=origin,
                    _source_time=source_time,
                    _received=received,
                    _expires=None if durable_body else expires,
                    _receipt_basis=receipt_basis,
                )
            self.revision += 1
        return bool(updates)

    def _accept_native(self, obs: Observation, state: SemanticState) -> None:
        self._identity(obs)
        self._put('menu.focus', state.to_dict(), obs, context='menu', policy='native_lifetime',
                  generation=state.generation)
        self.revision += 1

    def _invalidate_native(self) -> None:
        self._values.pop('menu.focus', None)
        self.revision += 1

    def _invalidate_source(self, source: str, reason: str) -> None:
        if source not in {'journal', 'status'}:
            raise ValueError('only_official_source_can_be_invalidated')
        changed = False
        for by_source in self._values.values():
            evidence = by_source.get(source)
            if evidence is not None and (not evidence.invalidated or evidence.reason != reason):
                by_source[source] = replace(evidence, invalidated=True, reason=reason)
                changed = True
        if changed:
            self.revision += 1

    def _current(self, evidence: StateEvidence, *, now: datetime | None = None) -> bool:
        if evidence.invalidated:
            return False
        now = self._now() if now is None else now
        source_local = self._source_local_time(evidence.source, evidence.source_timestamp)
        return ((source_local - now).total_seconds() <= 2
                and (_parse_ts(evidence.received_timestamp) - now).total_seconds() <= 2
                and (evidence.expires_at is None
                     or now <= _parse_ts(evidence.expires_at)))

    def _context(self, now: datetime | None = None) -> str | None:
        e = self._values.get('context.vehicle', {}).get('status')
        if e is None or not self._current(e, now=now):
            return None
        return 'conflict' if e.reason == 'context_conflict' else e.value

    def _evaluate_state(
        self,
        state_id: str,
        context: str | None,
        *,
        now: datetime,
        current_context: str | None,
    ) -> tuple[StateDefinition, str, Any, StateEvidence | None, str | None, list[StateEvidence], tuple[StateEvidence, ...]]:
        definition = DEFINITIONS[state_id]
        contextual = definition.contexts not in {('general',), ('menu',)}
        evidence = tuple(self._values.get(state_id, {}).values())
        status, value, reason = 'unknown', None, 'not_observed'
        primary = None
        current = [e for e in evidence if e.value is not None and self._current(e, now=now)]
        if current:
            available = current
        else:
            historical = [e for e in evidence if e.value is not None]
            non_invalidated = [e for e in historical if not e.invalidated]
            available = non_invalidated or historical
        if available:
            primary = max(available, key=lambda e: (_parse_ts(e.source_timestamp), e.seq))
            primary_local = self._source_local_time(primary.source, primary.source_timestamp)
            if max(primary_local, _parse_ts(primary.received_timestamp)) > now + timedelta(seconds=2):
                status, reason = 'unknown', 'clock_before_observation'
            elif state_id == 'context.vehicle' and type(primary.value) is tuple:
                status, reason = (('conflict', 'contradictory_vehicle_flags') if current
                                  else ('unknown', 'historical_context_conflict'))
            elif any(e.value != available[0].value for e in available):
                status, reason = (('conflict', 'sources_disagree') if current
                                  else ('unknown', 'historical_sources_disagree'))
            elif contextual and primary.context not in definition.contexts:
                status, reason = 'unknown', 'context_unverified'
            else:
                status, value, reason = ('current' if current else 'last_known'), primary.value, primary.reason
        elif evidence:
            primary = max(evidence, key=lambda e: (_parse_ts(e.source_timestamp), e.seq))
            reason = primary.reason
            if reason == 'not_applicable' and self._current(primary, now=now):
                status = 'not_applicable'
        if state_id == 'location.station':
            _d_def, d_status, d_value, _d_pri, _d_reason, _d_cur, _d_ev = self._evaluate_state(
                'vehicle.docked', None, now=now, current_context=current_context,
            )
            if d_status == 'conflict' and status == 'current':
                status, value, reason = 'conflict', None, 'docking_sources_disagree'
            elif d_status == 'current' and d_value is False:
                status, value, reason = 'not_applicable', None, 'undocked'
        if contextual and current_context == 'conflict':
            status, value, reason = 'conflict', None, 'context_conflict'
        elif contextual and current_context is not None and current_context not in definition.contexts:
            status, value, reason = 'not_applicable', None, 'context_not_applicable'
        # Menu labels are never offered as historical current-focus candidates.
        if state_id == 'menu.focus' and status == 'last_known':
            status, value, reason = 'unknown', None, 'native_expired'
        if context is not None and 'general' not in definition.contexts and context not in definition.contexts:
            status, value, reason = 'not_applicable', None, 'outside_requested_context'
        return definition, status, value, primary, reason, current, evidence

    def _read_state(self, state_id: str, context: str | None, *,
                    now: datetime, current_context: str | None) -> StateEntry:
        definition, status, value, primary, reason, current, evidence = self._evaluate_state(
            state_id, context, now=now, current_context=current_context,
        )
        expires = None if current and any(e.expires_at is None for e in current) else primary.expires_at if primary else None
        return StateEntry(state_id, definition.label, _safe_copy(value), definition.unit,
            definition.contexts, current_context, status, primary.source if primary else None,
            primary.source_timestamp if primary else None, primary.received_timestamp if primary else None,
            expires, _copy_evidence(evidence), reason, self.revision)

    def read_valid_value(self, state_id: str, context: str | None = None) -> Any:
        """Return valid (current or non-invalidated last_known) value without constructing StateEntry."""
        if context is not None and context not in CONTEXTS:
            raise ValueError('unknown_context')
        if state_id not in DEFINITIONS:
            raise KeyError(state_id)
        now = self._now()
        _definition, status, value, primary, _reason, _current, evidence = self._evaluate_state(
            state_id, context, now=now, current_context=self._context(now),
        )
        if status == 'current':
            return _safe_copy(value)
        if status != 'last_known':
            return None
        primary_source = primary.source if primary is not None else None
        if primary_source is not None:
            checked = [ev for ev in evidence if ev.source == primary_source] or evidence
        else:
            checked = evidence
        if any(ev.invalidated for ev in checked):
            return None
        return _safe_copy(value)

    def read_state(self, state_id: str, context: str | None = None) -> StateEntry:
        if context is not None and context not in CONTEXTS:
            raise ValueError('unknown_context')
        if state_id not in DEFINITIONS:
            raise KeyError(state_id)
        now = self._now()
        return self._read_state(state_id, context, now=now, current_context=self._context(now))

    def list_states(self, context: str | None = None) -> list[StateEntry]:
        if context is not None and context not in CONTEXTS:
            raise ValueError('unknown_context')
        now = self._now()
        current_context = self._context(now)
        return [self._read_state(key, context, now=now, current_context=current_context)
                for key, definition in DEFINITIONS.items()
                if context is None or 'general' in definition.contexts or context in definition.contexts]
