"""Speech for exploration scans: the discovery scan, each identified body and what was found on it.

Everything comes from the journal, so it does not depend on the game build. The game writes the class
of a body in English in every language, and it is spoken as written.

Only a ``Detailed`` scan is spoken. The game also writes ``AutoScan`` for stars and belts on arrival and
one ``NavBeaconDetail`` per body at a nav beacon, which would be a long list nobody asked for.
"""
from __future__ import annotations

import time
from typing import Any, Mapping

from .accessibility import AccessibilityEngine, FOCUS, INFO
from .i18n import pick, plural_en, t
from .protocol import SpeechMessage
from .ui.fss_polling import FSS_GUI_FOCUS

EVENTS = frozenset({
    'FSSDiscoveryScan',
    'FSSAllBodiesFound',
    'FSSBodySignals',
    'FSSSignalDiscovered',
    'SAAScanComplete',
    'SAASignalsFound',
    'Scan',
})

_NOTABLE_SIGNAL_TYPES: frozenset[str] = frozenset({
    'Station',
    'Outpost',
    'Megaship',
    'Installation',
    'Starport',
    'Orbis',
    'Ocellus',
    'Coriolis',
    'AsteroidBase',
    'Settlement',
    'NotableStellarPhenomena',
    'Combat',
    'ResourceExtraction',
    'Codex',
    'Titan',
    'TouristBeacon',
    'NavBeacon',
})

_NOTABLE_SIGNAL_PREFIXES: tuple[str, ...] = (
    '$Fixed_Event_Life_',
    '$Warzone_',
    '$MULTIPLAYER_SCENARIO',
    '$ListeningPost',
    '$Ancient_',
    '$Guardian_',
    '$Thargoid_',
    '$Generation_Ship',
    '$Megaship_',
)

_NOTABLE_USS_TYPES: frozenset[str] = frozenset({
    '$USS_Type_VeryValuableSalvage;',
    '$USS_Type_NonHuman;',
    '$USS_Type_MissionTarget;',
})

_NOTABLE_USS_KEYWORDS: tuple[str, ...] = (
    'high grade emissions',
    'non-human',
    'mission target',
)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ''


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _body_name(data: Mapping[str, Any]) -> str:
    """'AY Indi A 2' is said as 'A 2' inside AY Indi. A body with a name of its own keeps it."""
    name, system = _text(data.get('BodyName')), _text(data.get('StarSystem'))
    if system and name.casefold().startswith(system.casefold() + ' '):
        return name[len(system):].strip()
    return name


class ExplorationSpeech:
    def __init__(self, engine: AccessibilityEngine) -> None:
        self.engine = engine
        self._spoken: set[tuple[Any, ...]] = set()
        self.last_body: tuple[str, float] | None = None  # full name of the body spoken last, and when
        self.last_saa_body: tuple[str, float] | None = None  # full name of the body mapped last, and when
        self._dss_completed_body: tuple[str, float] | None = None
        self.body_count: int | None = None  # of this system, or None when all are known
        self.last_count: tuple[int, float] | None = None  # number of bodies spoken for a discovery scan, and when
        # Text, number of bodies and time of an 'all bodies found' in the scanner, where the screen mostly says it too.
        self.held_all_found: tuple[str, int | None, float] | None = None

    def reset(self) -> None:
        self._spoken.clear()
        self.body_count = None
        self._dss_completed_body = None

    def note_dss_completed(self, body_name: str | None) -> None:
        """Record a live DSS completion cue so a matching Journal SAAScanComplete is not spoken twice."""
        clean = _text(body_name)
        if clean:
            self._dss_completed_body = (clean.casefold(), time.monotonic())

    def on_journal(self, event: str | None, data: Mapping[str, Any], *, verbosity: str) -> list[SpeechMessage]:
        if event in ('LoadGame', 'FSDJump', 'CarrierJump'):
            self.reset()
            return []
        if event == 'FSSDiscoveryScan':
            # With all bodies known none can be missing, although the scanner's list drops one at times.
            progress = data.get('Progress')
            known = type(progress) in (int, float) and progress >= 1
            self.body_count = None if known else _count(data.get('BodyCount'))
        elif event == 'FSSAllBodiesFound':
            self.body_count = None
        if event not in EVENTS or verbosity == 'quiet':
            return []
        priority = FOCUS
        if event == 'FSSDiscoveryScan':
            text, key = self._discovery_scan(data), 'explore:discovery_scan'
            bodies = _count(data.get('BodyCount'))
            self.last_count = None if bodies is None else (bodies, time.monotonic())
        elif event == 'FSSAllBodiesFound':
            text, key = self._all_found(data), 'explore:all_bodies'
            focus = self.engine.read_state('navigation.gui_focus')
            if focus.status == 'current' and focus.value == FSS_GUI_FOCUS:
                self.held_all_found = text, _count(data.get('Count')), time.monotonic()
                return []  # runtime/fss_sync.py says it if the screen does not
        elif event == 'FSSSignalDiscovered':
            resolved = self._fss_signal_discovered(data)
            if resolved is None:
                return []
            dedup_key, text, label = resolved
            if dedup_key in self._spoken:
                return []
            self._spoken.add(dedup_key)
            key = f'explore:FSSSignalDiscovered:{data.get("SystemAddress")}:{label}'
            priority = INFO
        else:
            raw_body_name = _text(data.get('BodyName'))
            body = (event, data.get('SystemAddress'), data.get('BodyID'), raw_body_name.casefold())
            if event == 'Scan' and data.get('ScanType') != 'Detailed' or body in self._spoken:
                return []  # mapping a planet with probes writes its Scan a second time
            if event == 'Scan':
                text = self._body(data)
            elif event == 'FSSBodySignals':
                text = self._signals(data)
            elif event == 'SAAScanComplete':
                dss_done = self._dss_completed_body
                if (
                    dss_done is not None
                    and raw_body_name
                    and dss_done[0] == raw_body_name.casefold()
                    and (time.monotonic() - dss_done[1]) <= 3.0
                ):
                    self._spoken.add(body)
                    self.last_saa_body = raw_body_name, time.monotonic()
                    return []
                text = self._saa_scan_complete(data)
            else:
                text = self._saa_signals_found(data)
            key = f'explore:{event}:{body[1]}:{body[2]}'
            if text:
                self._spoken.add(body)
                if event == 'Scan':
                    self.last_body = raw_body_name, time.monotonic()
                elif event == 'SAAScanComplete':
                    self.last_saa_body = raw_body_name, time.monotonic()
        return [self.engine.make_message(text, priority, key, scope='journal_event')] if text else []

    @staticmethod
    def _discovery_scan(data: Mapping[str, Any]) -> str:
        parts = [pick('탐색 스캔 완료', 'Discovery scan complete')]
        bodies, others = _count(data.get('BodyCount')), _count(data.get('NonBodyCount'))
        if bodies is not None:
            parts.append(t('천체 {n}개', '{bodies}', n=bodies, bodies=plural_en(bodies, 'body', 'bodies')))
        if others:
            parts.append(t('기타 신호 {n}개', '{others}', n=others, others=plural_en(others, 'other signal')))
        return ', '.join(parts)

    @staticmethod
    def _all_found(data: Mapping[str, Any]) -> str:
        count = _count(data.get('Count'))
        if not count:
            return pick('모든 천체 발견', 'All bodies found')
        return t('모든 천체 발견, {n}개', 'All bodies found, {n}', n=count)

    @staticmethod
    def _body(data: Mapping[str, Any]) -> str:
        name = _body_name(data)
        if not name:
            return ''
        parts = [name]
        planet, star = _text(data.get('PlanetClass')), _text(data.get('StarType'))
        if planet:
            parts.append(planet)
        elif star:
            parts.append(t('{star}형 항성', 'Class {star} star', star=star))
        distance = data.get('DistanceFromArrivalLS')
        if type(distance) in (int, float) and distance >= 1:
            parts.append(t('{n}광초', '{n} light seconds', n=round(distance)))
        if _text(data.get('TerraformState')) == 'Terraformable':
            parts.append(pick('테라포밍 가능', 'terraformable'))
        if data.get('Landable') is True:
            parts.append(pick('착륙 가능', 'landable'))
        if data.get('WasDiscovered') is False:
            parts.append(pick('최초 발견', 'not discovered before'))
        return ', '.join(parts)

    @staticmethod
    def _resolved_label(*candidates: str) -> str:
        for cand in candidates:
            if cand and not cand.startswith('$'):
                return cand
        return ''

    @classmethod
    def _extract_signals(cls, rows: Any) -> list[str]:
        if not isinstance(rows, list):
            return []
        found: list[str] = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            kind = cls._resolved_label(_text(row.get('Type_Localised')), _text(row.get('Type')))
            count = _count(row.get('Count'))
            if kind and count:
                found.append(f'{kind} {count}')
        return found

    @classmethod
    def _signals(cls, data: Mapping[str, Any]) -> str:
        name = _body_name(data)
        if not name:
            return ''
        found = cls._extract_signals(data.get('Signals'))
        if not found:
            return ''
        return t('{name} 신호, {found}', '{name} signals, {found}', name=name, found=', '.join(found))

    @staticmethod
    def _saa_scan_complete(data: Mapping[str, Any]) -> str:
        name = _body_name(data)
        if not name:
            return ''
        parts = [t('지표면 스캔 완료, {name}', 'Surface scan complete, {name}', name=name)]
        probes = _count(data.get('ProbesUsed'))
        target = _count(data.get('EfficiencyTarget'))
        if probes is not None:
            if target is not None and target > 0:
                if probes <= target:
                    parts.append(t(
                        '프로브 {n}개, 효율 목표 {target}개 달성',
                        '{probes}, efficiency target {target} met',
                        n=probes,
                        probes=plural_en(probes, 'probe'),
                        target=target,
                    ))
                else:
                    parts.append(t(
                        '프로브 {n}개, 효율 목표 {target}개',
                        '{probes}, efficiency target {target}',
                        n=probes,
                        probes=plural_en(probes, 'probe'),
                        target=target,
                    ))
            else:
                parts.append(t('프로브 {n}개', '{probes}', n=probes, probes=plural_en(probes, 'probe')))
        return ', '.join(parts)

    @classmethod
    def _saa_signals_found(cls, data: Mapping[str, Any]) -> str:
        name = _body_name(data)
        if not name:
            return ''
        found = cls._extract_signals(data.get('Signals'))
        genuses: list[str] = []
        seen_genera: set[str] = set()
        raw_genuses = data.get('Genuses')
        if isinstance(raw_genuses, list):
            for row in raw_genuses:
                if not isinstance(row, Mapping):
                    continue
                genus = cls._resolved_label(_text(row.get('Genus_Localised')), _text(row.get('Genus')))
                if genus:
                    norm = genus.casefold()
                    if norm not in seen_genera:
                        seen_genera.add(norm)
                        genuses.append(genus)
        if found and genuses:
            return t(
                '{name} 지표면 신호, {found}, 생물 속 {genuses}',
                '{name} surface signals, {found}, genuses {genuses}',
                name=name,
                found=', '.join(found),
                genuses=', '.join(genuses),
            )
        if found:
            return t(
                '{name} 지표면 신호, {found}',
                '{name} surface signals, {found}',
                name=name,
                found=', '.join(found),
            )
        if genuses:
            return t(
                '{name} 생물 속, {genuses}',
                '{name} genuses, {genuses}',
                name=name,
                genuses=', '.join(genuses),
            )
        return ''

    @classmethod
    def _fss_signal_discovered(cls, data: Mapping[str, Any]) -> tuple[tuple[Any, ...], str, str] | None:
        sig_type = _text(data.get('SignalType'))
        if sig_type == 'FleetCarrier':
            return None
        sig_name = _text(data.get('SignalName'))
        sig_loc = _text(data.get('SignalName_Localised'))
        uss_type = _text(data.get('USSType'))
        uss_loc = _text(data.get('USSType_Localised'))
        is_station = data.get('IsStation') is True

        is_uss = sig_type == 'USS' or bool(uss_type) or sig_name == '$USS;'
        if is_uss:
            notable_uss = (
                uss_type in _NOTABLE_USS_TYPES
                or any(kw in uss_type.casefold() for kw in _NOTABLE_USS_KEYWORDS)
                or any(kw in uss_loc.casefold() for kw in _NOTABLE_USS_KEYWORDS)
            )
            if not notable_uss:
                return None
            label = cls._resolved_label(uss_loc, uss_type, sig_loc, sig_name)
        else:
            notable_poi = (
                sig_type in _NOTABLE_SIGNAL_TYPES
                or is_station
                or any(sig_name.startswith(prefix) for prefix in _NOTABLE_SIGNAL_PREFIXES)
                or (bool(sig_name) and not sig_name.startswith('$') and data.get('TimeRemaining') is None)
            )
            if not notable_poi:
                return None
            label = cls._resolved_label(sig_loc, sig_name)

        if not label or label.startswith('$'):
            return None
        threat = _count(data.get('ThreatLevel'))
        if threat:
            text = t('신호 발견, {label}, 위협 {n}', 'Signal discovered, {label}, threat {n}', label=label, n=threat)
        else:
            text = t('신호 발견, {label}', 'Signal discovered, {label}', label=label)
        dedup_key = (
            'FSSSignalDiscovered',
            data.get('SystemAddress'),
            sig_name.casefold(),
            uss_type.casefold(),
            threat,
            label.casefold(),
        )
        return dedup_key, text, label
