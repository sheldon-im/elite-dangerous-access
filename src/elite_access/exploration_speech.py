"""Speech for exploration scans: the discovery scan, each identified body and what was found on it.

Everything comes from the journal, so it does not depend on the game build. The game writes the class
of a body in English in every language, and it is spoken as written.

Only a ``Detailed`` scan is spoken. The game also writes ``AutoScan`` for stars and belts on arrival and
one ``NavBeaconDetail`` per body at a nav beacon, which would be a long list nobody asked for.
"""
from __future__ import annotations

import time
from typing import Any, Mapping

from .accessibility import AccessibilityEngine, FOCUS
from .i18n import pick, plural_en, t
from .protocol import SpeechMessage
from .ui.fss_polling import FSS_GUI_FOCUS

EVENTS = frozenset({'FSSDiscoveryScan', 'FSSAllBodiesFound', 'FSSBodySignals', 'Scan'})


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
        self.body_count: int | None = None  # of this system, or None when all are known
        self.last_count: tuple[int, float] | None = None  # number of bodies spoken for a discovery scan, and when
        # Text, number of bodies and time of an 'all bodies found' in the scanner, where the screen mostly says it too.
        self.held_all_found: tuple[str, int | None, float] | None = None

    def reset(self) -> None:
        self._spoken.clear()
        self.body_count = None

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
        else:
            body = (event, data.get('SystemAddress'), data.get('BodyID'), _text(data.get('BodyName')))
            if event == 'Scan' and data.get('ScanType') != 'Detailed' or body in self._spoken:
                return []  # mapping a planet with probes writes its Scan a second time
            text = self._body(data) if event == 'Scan' else self._signals(data)
            key = f'explore:{event}:{body[1]}:{body[2]}'
            if text:
                self._spoken.add(body)
                if event == 'Scan':
                    self.last_body = body[3], time.monotonic()
        return [self.engine.make_message(text, FOCUS, key, scope='journal_event')] if text else []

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
    def _signals(data: Mapping[str, Any]) -> str:
        name, rows = _body_name(data), data.get('Signals')
        if not name or not isinstance(rows, list):
            return ''
        found = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            kind, count = _text(row.get('Type_Localised')) or _text(row.get('Type')), _count(row.get('Count'))
            if kind and not kind.startswith('$') and count:
                found.append(f'{kind} {count}')
        if not found:
            return ''
        return t('{name} 신호, {found}', '{name} signals, {found}', name=name, found=', '.join(found))
