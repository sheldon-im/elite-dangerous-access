"""User commands and verbosity, independent of hotkey registration and output.

Callbacks return messages. The host owns Windows hotkeys, the speaker and the
research-stop action; this module never injects input or calls NVDA itself.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from typing import Any

from .accessibility import (
    AccessibilityEngine, FOCUS, FOOT_ALERTS, GUI_FOCUS, INFO, ROLES, STATUS_ALERTS,
)
from .i18n import is_korean, pick, plural_en, position_text, t
from .protocol import Observation, SemanticState, SpeechMessage
from .official_data import OfficialSample
from .ship_feedback import ShipOperationFeedback


class _LocalizedMapping(Mapping[str, str]):
    def __init__(self, pairs: dict[str, tuple[str, str]]) -> None:
        self._pairs = pairs

    def __getitem__(self, key: str) -> str:
        ko, en = self._pairs[key]
        return pick(ko, en)

    def __iter__(self) -> Iterator[str]:
        return iter(self._pairs)

    def __len__(self) -> int:
        return len(self._pairs)

    def __contains__(self, key: object) -> bool:
        return key in self._pairs


HOTKEY_COMMANDS = {"Ctrl+Alt+F9": "help", "Ctrl+Alt+F10": "repeat", "Ctrl+Alt+F11": "verbosity"}
VERBOSITIES = ("quiet", "normal", "verbose")
_VERBOSITY_NAME_PAIRS: dict[str, tuple[str, str]] = {
    "quiet": ("조용히", "quiet"),
    "normal": ("보통", "normal"),
    "verbose": ("자세히", "verbose"),
}
VERBOSITY_NAMES: Mapping[str, str] = _LocalizedMapping(_VERBOSITY_NAME_PAIRS)
_PAST_WARNING_NAME_PAIRS: dict[str, tuple[str, str]] = {
    "low_fuel": ("연료 부족", "low fuel"),
    "overheating": ("과열", "overheating"),
    "danger": ("위험 상태", "in danger"),
    "interdicted": ("인터딕션", "interdiction"),
    "low_oxygen": ("산소 부족", "low oxygen"),
    "low_health": ("체력 낮음", "low health"),
    "very_cold": ("매우 추운 환경", "very cold"),
    "very_hot": ("매우 뜨거운 환경", "very hot"),
}
PAST_WARNING_NAMES: Mapping[str, str] = _LocalizedMapping(_PAST_WARNING_NAME_PAIRS)


def help_text(mode: str = "research") -> str:
    if is_korean():
        stop_desc = "연구 중지" if mode == "research" else "접근성 안내 중지, 게임은 유지됩니다"
        return (
            "접근성 도움말. 컨트롤 알트 F9, 도움말. 컨트롤 알트 F10, 현재 상태 다시 듣기. "
            f"컨트롤 알트 F11, 안내량 변경. 컨트롤 알트 F12, {stop_desc}. "
            "인게임에서 슬래시 키(도보에서는 알트 슬래시)로 함선 상태 및 제어 대시보드를 열고 닫습니다. "
            "기존 게임 키는 그대로 사용합니다. 조용히 모드에서도 현재 메뉴 안내와 위험 경고는 유지됩니다. "
            "확인되지 않은 메뉴 항목은 읽지 않습니다. 현재 상태가 만료되면 마지막 확인 상태와 경과 시간을 구분해 읽습니다."
        )
    stop_desc = (
        "stop research"
        if mode == "research"
        else "stop accessibility announcements while keeping the game running"
    )
    return (
        "Accessibility help. Control Alt F9, help. Control Alt F10, repeat current state. "
        f"Control Alt F11, change verbosity. Control Alt F12, {stop_desc}. "
        "In game, press slash (Alt+slash on foot) to open or close the ship status and control dashboard. "
        "Standard game keys continue to work normally. Quiet mode still announces current menu focus and hazard warnings. "
        "Unverified menu items are never spoken. When state expires, the last confirmed state and elapsed time are clearly distinguished."
    )


def __getattr__(name: str) -> Any:
    if name == "HELP_TEXT":
        return help_text("research")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _format_number(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _format_scalar_unit(num_str: str, unit: str | None) -> str:
    if not unit:
        return num_str
    if is_korean():
        return f"{num_str}{unit}"
    if unit == "%":
        return f"{num_str}%"
    if num_str == "1" and unit in {"tons", "jumps", "degrees", "credits"}:
        return f"1 {unit[:-1]}"
    return f"{num_str} {unit}"


class AssistiveController:
    _DISCRETE = frozenset({'context.vehicle', 'vehicle.docked', 'vehicle.landed',
        'flight.supercruise', 'flight.fsd_jump', 'flight.mass_locked', 'flight.fsd_charging',
        'flight.fsd_cooldown', 'controls.landing_gear', 'controls.flight_assist',
        'controls.hardpoints', 'controls.cargo_scoop', 'controls.pips', 'controls.fire_group'})
    _BRIEF = _DISCRETE - frozenset(key for key in _DISCRETE if key.startswith('controls.'))
    _NORMAL = _BRIEF | {'navigation.gui_focus', 'fuel.main', 'suit.oxygen', 'suit.health',
                        'location.system', 'location.station'}

    def __init__(self, engine: AccessibilityEngine, *, verbosity: str = 'normal', mode: str = 'research',
                 ship_feedback: bool | None = None) -> None:
        if verbosity not in VERBOSITIES or mode not in {'research', 'product'}:
            raise ValueError('invalid verbosity or mode')
        self.engine, self.verbosity, self.mode = engine, verbosity, mode
        self._last_verbose_signature = None
        use_feedback = (mode == 'product') if ship_feedback is None else bool(ship_feedback)
        self._ship_feedback = ShipOperationFeedback(engine) if use_feedback else None

    def _message(self, text, key, priority=FOCUS, *, scope='catalog', expires_at=None, fixed=False):
        if fixed:
            return SpeechMessage(text, priority, key, live_eligible=self.engine.live)
        return self.engine.make_message(text, priority, key, scope=scope, expires_at=expires_at)

    def message_is_current(self, message: SpeechMessage) -> bool:
        return self.engine.message_is_current(message)

    def list_states(self, context=None):
        return self.engine.list_states(context)

    def read_state(self, state_id, context=None):
        return self.engine.read_state(state_id, context)

    def command_callbacks(self) -> dict[str, Callable[[], list[SpeechMessage]]]:
        return {key: (lambda command=key: self.handle_command(command))
                for key in ('help', 'repeat', 'verbosity')}

    def handle_command(self, command: str) -> list[SpeechMessage]:
        if command == 'help':
            return [self._message(help_text(mode=self.mode), 'command:help', fixed=True)]
        if command == 'repeat':
            return self._repeat()
        if command == 'verbosity':
            self.verbosity = VERBOSITIES[(VERBOSITIES.index(self.verbosity) + 1) % len(VERBOSITIES)]
            self._last_verbose_signature = None
            return [self._message(
                t('안내량 {level}', 'Verbosity {level}', level=VERBOSITY_NAMES[self.verbosity]),
                'command:verbosity',
                fixed=True,
            )]
        return [self._message(
            pick(
                '알 수 없는 접근성 명령입니다. 컨트롤 알트 F9로 도움말을 들을 수 있습니다.',
                'Unknown accessibility command. Press Control Alt F9 for help.',
            ),
            'command:unknown',
            fixed=True,
        )]

    def consume_command(self, command: str) -> list[SpeechMessage]:
        return self.handle_command(command)

    def _expiry(self, entries):
        from datetime import timedelta
        from .protocol import parse_timestamp
        times = [self.engine._clock() + timedelta(seconds=self.engine.max_age_seconds)]
        times.extend(parse_timestamp(item.expires_at) for item in entries
                     if item.status == 'current' and item.expires_at is not None)
        return min(times)

    def consume(self, observation: Observation | Mapping[str, Any]) -> list[SpeechMessage]:
        messages = self.engine.consume(observation)
        return self._after_consume(observation, messages)

    def consume_official(self, observation: Observation | Mapping[str, Any],
                         sample: OfficialSample) -> list[SpeechMessage]:
        return self._after_consume(observation, self.engine.consume_official(observation, sample))

    def _after_consume(self, observation, messages):
        if self._ship_feedback is not None:
            messages = list(messages)
            messages.extend(self._ship_feedback.on_observation(observation, verbosity=self.verbosity))
        if self.verbosity == 'quiet':
            return [message for message in messages if message.priority >= FOCUS]
        if (self._ship_feedback is not None and self._ship_feedback.post_jump_avoidance_enabled
                and any(m.key in ('ship:fsd_arrival_safety', 'ship:fsd_system_overview') for m in messages)):
            messages = [
                replace(m, priority=FOCUS + 2) if m.key == 'journal:FSDJump' else m
                for m in messages
            ]
        source = observation.source if isinstance(observation, Observation) else observation.get('source') if isinstance(observation, Mapping) else None
        if self.verbosity == 'verbose' and source == 'status' and self.engine.last_rejection is None:
            entries = [item for item in self.list_states() if item.id in self._DISCRETE]
            signature = (self.engine.build_id, self.engine.session_id,
                         tuple((item.id, item.status, item.value) for item in entries))
            if signature != self._last_verbose_signature:
                self._last_verbose_signature = signature
                details, used = self._details(entries, 'current', only=self._DISCRETE)
                if details:
                    messages.append(self._message(
                        t('조종 상태: {details}', 'Controls: {details}', details=', '.join(details)),
                        'status:verbose_controls', INFO, expires_at=self._expiry(used),
                    ))
        return sorted(messages, key=lambda item: -item.priority)

    def _details(self, entries, freshness, *, only=None):
        selected = [item for item in entries if item.status == freshness and item.value is not None
                    and item.id != 'menu.focus' and not item.id.startswith('warning.')
                    and (only is None or item.id in only)]
        by_id = {item.id: item for item in selected}
        result, used = [], []
        vehicle_labels = {
            'ship': pick('본선 탑승', 'In ship'),
            'fighter': pick('파이터 탑승', 'In fighter'),
            'srv': pick('SRV 탑승', 'In SRV'),
            'on_foot': pick('도보 상태', 'On foot'),
        }
        pip_names = ('시스템', '엔진', '무기') if is_korean() else ('Systems', 'Engines', 'Weapons')
        for item in selected:
            key, value = item.id, item.value
            text = None
            if key == 'context.vehicle':
                text = vehicle_labels.get(value)
            elif key == 'navigation.gui_focus':
                text = GUI_FOCUS.get(value)
            elif key in {'controls.landing_gear', 'controls.hardpoints', 'controls.cargo_scoop'}:
                text = f"{item.label} {pick('전개', 'deployed') if value else pick('수납', 'retracted')}"
            elif key == 'controls.flight_assist':
                text = f"{item.label} {pick('켜짐', 'on') if value else pick('꺼짐', 'off')}"
            elif key == 'controls.pips':
                text = pick('전력 배분 ', 'Pips ') + ', '.join(
                    f'{name} {_format_number(v)}' for name, v in zip(pip_names, value)
                )
            elif key == 'position.altitude_mean_radius':
                continue
            elif type(value) is bool:
                text = item.label if value else None
            elif type(value) in (int, float):
                text = f'{item.label} {_format_scalar_unit(_format_number(value), item.unit)}'
                if key == 'position.altitude' and by_id.get('position.altitude_mean_radius') is not None and by_id['position.altitude_mean_radius'].value is True:
                    text += pick(', 평균 반지름 기준', ', from mean radius')
            elif isinstance(value, str):
                text = f'{item.label} {value}'
            if text:
                result.append(text)
                used.append(item)
        return result, used

    @staticmethod
    def _menu_details(state: SemanticState) -> str:
        parts = [state.label, ROLES.get(state.role, state.role)]
        if state.value is not None:
            parts.append(str(state.value))
        if state.selected is not None:
            parts.append(pick('선택됨', 'selected') if state.selected else pick('선택되지 않음', 'not selected'))
        if state.enabled is False:
            parts.append(pick('사용할 수 없음', 'unavailable'))
        if state.position is not None and state.count is not None:
            parts.append(position_text(state.position, state.count))
        return ', '.join(str(part) for part in parts if part is not None)

    def _repeat(self) -> list[SpeechMessage]:
        from .protocol import parse_timestamp
        entries = self.list_states()
        by_id = {item.id: item for item in entries}
        result = []
        for _, text, priority, name in STATUS_ALERTS + FOOT_ALERTS:
            item = by_id['warning.' + name]
            if item.status == 'current' and item.value is True:
                result.append(self._message(text, 'repeat:' + name, priority,
                    scope='status', expires_at=self._expiry([item])))
        menu = by_id['menu.focus']
        if menu.status == 'current':
            result.append(self._message(self._menu_details(SemanticState.from_dict(menu.value)),
                'repeat:menu', scope='native', expires_at=self._expiry([menu])))
        elif menu.reason == 'native_expired':
            result.append(self._message(
                pick(
                    '메뉴 정보가 오래되어 현재 항목을 확인할 수 없습니다.',
                    'Menu information is stale; current item cannot be verified.',
                ),
                'repeat:menu_expired', scope='native',
            ))
        else:
            result.append(self._message(
                pick(
                    '현재 메뉴 항목은 확인되지 않았습니다.',
                    'Current menu item is not verified.',
                ),
                'repeat:menu_unknown', scope='native',
            ))
        wanted = None if self.verbosity == 'verbose' else self._NORMAL
        current, used = self._details(entries, 'current', only=wanted)
        if self.engine.status_availability() == 'current':
            text = (
                t('게임 상태: {details}', 'Game state: {details}', details=', '.join(current))
                if current
                else pick(
                    '상태 파일은 수신했지만 안내할 필드를 확인하지 못했습니다.',
                    'Status file received, but no reportable fields were verified.',
                )
            )
            result.append(self._message(text, 'repeat:status', expires_at=self._expiry(used)))
        else:
            previous = self.engine.last_known_status_snapshot()
            if previous is not None:
                historical = [item for item in entries if item.source == 'status']
                details, _ = self._details(historical, 'last_known', only=wanted)
                names = [PAST_WARNING_NAMES[item.id.removeprefix('warning.')]
                         for item in historical if item.id.startswith('warning.')
                         and item.status == 'last_known' and item.value is True]
                if names:
                    details.append(t(
                        '당시 {names} 경고가 기록되어 있었습니다',
                        'warnings recorded at that time: {names}',
                        names=', '.join(names),
                    ))
                invalidated = any(e.source == 'status' and e.invalidated for item in historical for e in item.evidence)
                prefix = (
                    pick(
                        '게임 상태의 문맥 또는 수집 연속성을 확인할 수 없어 현재 상태를 확인할 수 없습니다. ',
                        'Game state context or continuity could not be verified, so current state is unavailable. ',
                    )
                    if invalidated
                    else pick(
                        '게임 상태 정보가 오래되어 현재 상태를 확인할 수 없습니다. ',
                        'Game state is stale, so current state is unavailable. ',
                    )
                )
                age_sec = math.ceil(previous.age_seconds)
                details_str = (
                    ', '.join(details)
                    if details
                    else pick('안내할 필드를 확인하지 못했습니다.', 'no reportable fields verified.')
                )
                text = prefix + t(
                    '마지막으로 {age}초 전에 확인한 상태입니다. 당시 기록: {details}',
                    'Last verified {age_en} ago. Recorded then: {details}',
                    age=age_sec,
                    age_en=plural_en(age_sec, 'second'),
                    details=details_str,
                )
                result.append(self._message(text, 'repeat:status_last_known'))
            else:
                if not self.engine.session_active:
                    text = pick(
                        '게임 세션이 종료되어 상태 기록을 폐기했습니다.',
                        'Game session ended; status history was cleared.',
                    )
                elif self.engine.status_availability() == 'expired':
                    text = pick(
                        '현재 시각과 관측 시각이 맞지 않아 상태를 확인할 수 없습니다.',
                        'Observation clock mismatch; current status cannot be verified.',
                    )
                else:
                    text = pick('아직 게임 상태를 받지 못했습니다.', 'No game status received yet.')
                result.append(self._message(text, 'repeat:status_unknown'))
            if current:
                result.append(self._message(
                    t('공식 전환 기록: {details}', 'Official transition record: {details}', details=', '.join(current)),
                    'repeat:journal_state', expires_at=self._expiry(used),
                ))
        conflicts = [item.label for item in entries if item.status == 'conflict']
        if conflicts:
            result.append(self._message(
                t(
                    '출처 또는 문맥이 서로 달라 확인할 수 없습니다: {items}',
                    'Conflicting sources or context; cannot verify: {items}',
                    items=', '.join(conflicts),
                ),
                'repeat:state_conflict',
            ))
        historical_journal = [item for item in entries if item.source == 'journal' and item.status == 'last_known']
        details, _ = self._details(historical_journal, 'last_known', only=wanted)
        if details:
            oldest = min(parse_timestamp(item.source_timestamp) for item in historical_journal)
            age = max(0, math.ceil((self.engine._clock() - oldest).total_seconds()))
            result.append(self._message(
                t(
                    '전환 기록의 연속성을 확인할 수 없습니다. {age}초 전 마지막 기록: {details}',
                    'Transition record continuity cannot be verified. Last recorded {age_en} ago: {details}',
                    age=age,
                    age_en=plural_en(age, 'second'),
                    details=', '.join(details),
                ),
                'repeat:journal_last_known',
            ))
        return sorted(result, key=lambda item: -item.priority)
