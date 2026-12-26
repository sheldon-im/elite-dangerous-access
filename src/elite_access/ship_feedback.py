"""Instant non-steering ship operation feedback from verified Status and Journal transitions.

Pure transition tracker: never injects input or fabricates values on the first
baseline snapshot. Respects verbosity levels (quiet, normal, verbose), speaks
official game Journal strings directly without forced translation tables, and
renders pure mod-owned toggles and coaching in KO/EN via ``elite_access.i18n``.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

from .accessibility import AccessibilityEngine, FOCUS, INFO, WARNING
from .dashboard import SCOOPABLE_STAR_CLASSES, find_module_issues, format_module_label
from .exploration_speech import ExplorationSpeech
from .i18n import format_credits, format_tons, pick, plural_en, t
from .post_jump_avoidance_helpers import format_post_jump_arrival_lead
from .protocol import Observation, SpeechMessage
from .state_catalog import state_entry_value
from .system_overview import format_system_overview, resolve_arrival_star_class


_CAMEL_BOUNDARY_RE = re.compile(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])')
_TRAILING_DIGITS_RE = re.compile(r'\d+$')
_STATION_DEST_RE = re.compile(
    r'\b(?:station|starport|spaceport|port|hub|outpost|dock|orbital|terminal|gateway|citadel|enterprise|ring\s+station)\b',
    re.IGNORECASE,
)
_NON_STATION_POI_RE = re.compile(
    r'\b(?:resource\s+extraction|conflict\s+zone|nav\s+beacon|compromised|pirate\s+activity|'
    r'signal|emissions|wreckage|debris|hotspot|belt\s+cluster|asteroid\s+cluster|tourist\s+beacon)\b|'
    r'\b[a-e]\s+ring\b',
    re.IGNORECASE,
)
_TARGET_HULL_MILESTONES: tuple[int, ...] = (75, 50, 25, 10)
_TARGET_HEALTH_STEP_PCT: float = 25.0


def _fmt_pip(v: float) -> str:
    return f'{v:.1f}'.rstrip('0').rstrip('.')


def _humanize_enum_token(raw: str) -> str:
    cleaned = raw.strip().strip('$').rstrip(';').strip()
    if not cleaned:
        return ''
    cleaned = _TRAILING_DIGITS_RE.sub('', cleaned)
    spaced = _CAMEL_BOUNDARY_RE.sub(' ', cleaned).replace('_', ' ')
    words = [w for w in spaced.split() if w]
    if not words:
        return ''
    out = ' '.join(w.lower() if w.isupper() and len(w) > 3 else w for w in words)
    return out[0].upper() + out[1:]


class ShipOperationFeedback:
    """Emit concise NVDA confirmations when discrete ship controls or states change."""

    # Tuple: (state_id, on_ko, on_en, off_ko, off_en, key, prio)
    _TOGGLE_STATES: tuple[tuple[str, str, str, str, str, str, int], ...] = (
        ('controls.landing_gear', '착륙 장치 전개', 'Landing gear deployed', '착륙 장치 수납', 'Landing gear retracted', 'ship:landing_gear', FOCUS),
        ('controls.hardpoints', '하드포인트 전개', 'Hardpoints deployed', '하드포인트 수납', 'Hardpoints retracted', 'ship:hardpoints', FOCUS),
        ('controls.cargo_scoop', '화물 스쿠프 전개', 'Cargo scoop deployed', '화물 스쿠프 수납', 'Cargo scoop retracted', 'ship:cargo_scoop', FOCUS),
        ('controls.flight_assist', '비행 보조 켜짐', 'Flight assist on', '비행 보조 꺼짐', 'Flight assist off', 'ship:flight_assist', FOCUS),
        ('controls.hud_analysis_mode', 'HUD 분석 모드', 'HUD analysis mode', 'HUD 전투 모드', 'HUD combat mode', 'ship:hud_mode', FOCUS),
        ('controls.lights', '함선 라이트 켜짐', 'Ship lights on', '함선 라이트 꺼짐', 'Ship lights off', 'ship:lights', FOCUS),
        ('controls.night_vision', '야간 투시 켜짐', 'Night vision on', '야간 투시 꺼짐', 'Night vision off', 'ship:night_vision', FOCUS),
        ('controls.silent_running', '사일런트 러닝 켜짐', 'Silent running on', '사일런트 러닝 꺼짐', 'Silent running off', 'ship:silent_running', WARNING),
        ('vehicle.shields_up', '보호막 활성화', 'Shields online', '보호막 해제', 'Shields offline', 'ship:shields_up', WARNING),
        ('flight.mass_locked', 'FSD 질량 잠금', 'FSD mass locked', 'FSD 질량 잠금 해제', 'FSD mass lock cleared', 'ship:mass_locked', INFO),
        ('flight.fsd_charging', 'FSD 충전 시작', 'FSD charging', 'FSD 충전 종료', 'FSD charge ended', 'ship:fsd_charging', FOCUS),
        ('flight.fsd_cooldown', 'FSD 냉각 중', 'FSD cooldown active', 'FSD 냉각 완료', 'FSD cooldown complete', 'ship:fsd_cooldown', INFO),
        ('flight.glide_mode', '글라이드 모드 진입', 'Glide engaged', '글라이드 모드 종료', 'Glide ended', 'ship:glide_mode', INFO),
        ('flight.scooping_fuel', '연료 스쿠핑 시작', 'Fuel scooping started', '연료 스쿠핑 종료', 'Fuel scooping ended', 'ship:fuel_scoop', INFO),
        ('flight.supercruise_overcharge', '슈퍼크루즈 과충전 활성화', 'Supercruise Overcharge active', '슈퍼크루즈 과충전 해제', 'Supercruise Overcharge disengaged', 'ship:sco', FOCUS),
        ('flight.supercruise_assist', '슈퍼크루즈 어시스트 활성화', 'Supercruise Assist active', '슈퍼크루즈 어시스트 해제', 'Supercruise Assist disengaged', 'ship:sca', FOCUS),
        ('context.in_operation', '오퍼레이션 모드 진입', 'Operation mode entered', '오퍼레이션 모드 종료', 'Operation mode exited', 'ship:in_operation', INFO),
    )

    _VERBOSE_ONLY_TOGGLES: tuple[tuple[str, str, str, str, str, str, int], ...] = ()

    # Official English human-spaced forms for Journal CrimeType enum IDs.
    _CRIME_TYPE_LABELS: dict[str, str] = {
        'assault': 'Assault',
        'murder': 'Murder',
        'piracy': 'Piracy',
        'interdiction': 'Interdiction',
        'illegalcargo': 'Illegal cargo',
        'disobeypolice': 'Disobey police',
        'fireinnofirezone': 'Firing in no-fire zone',
        'fireinnofirezoneturret': 'Turret firing in no-fire zone',
        'gainincidentalfine': 'Incidental fine',
        'collidingatspeedinnofirezone': 'Speeding collision in no-fire zone',
        'collidingatspeedinnofirezone_hulldamage': 'Speeding collision in no-fire zone',
        'recklessweaponsdischarge': 'Reckless weapons discharge',
        'dockingminorblockingairlock': 'Blocking airlock',
        'dockingmajorblockingairlock': 'Blocking airlock',
        'dockingminorblockinglandingpad': 'Blocking landing pad',
        'dockingmajorblockinglandingpad': 'Blocking landing pad',
        'dockingminortresspass': 'Station trespass',
        'dockingmajortresspass': 'Station trespass',
        'dockingminortrespass': 'Station trespass',
        'dockingmajortrespass': 'Station trespass',
        'dumpingdangerous': 'Dumping dangerous cargo',
        'dumpingnearstation': 'Dumping cargo near station',
        'passengerwanted': 'Wanted passenger',
    }

    _SCAN_TYPE_LABELS: dict[str, str] = {
        'cargo': 'Cargo',
        'crime': 'Crime',
        'data': 'Data',
        'link': 'Data Link',
    }

    _VOUCHER_TYPE_LABELS: dict[str, str] = {
        'bounty': 'Bounty',
        'combatbond': 'Combat Bond',
        'trade': 'Trade Dividend',
        'settlement': 'Settlement',
        'scannable': 'Scannable',
        'codex': 'Codex',
    }

    # $-token prefixes used ONLY for ReceiveText priority, key, and quiet-mode gating.
    # Spoken text always comes from Message_Localised (and From_Localised when distinct).
    # Tuple: (prefixes, priority, key, allow_in_quiet)
    _RECEIVE_TEXT_RULES: tuple[tuple[tuple[str, ...], int, str, bool], ...] = (
        (('$DockingPadBlockHostileComms',), WARNING + 15, 'ship:station_warning', True),
        (('$DockingPadBlockWarningComms',), WARNING + 10, 'ship:station_warning', True),
        (
            ('$STATION_Trespass', '$STATION_Loitering', '$STATION_PadLoitering', '$STATION_WeaponFire', '$STATION_Attacked'),
            WARNING, 'ship:station_warning', True,
        ),
        (
            (
                '$Pirate_OnStartScanCargo', '$Pirate_OnDeclareCargo', '$Pirate_OnDemandCargo',
                '$Pirate_OnStartAttack', '$Pirate_OnAttack', '$Police_Attack', '$Police_CrimeDetected',
            ),
            WARNING, 'ship:npc_warning', True,
        ),
        # The bare '$STATION_docking_denied;' only repeats the DockingDenied event. Longer forms add a reason.
        (('$STATION_docking_denied_',), FOCUS, 'ship:station_notice', False),
        (('$STATION_NoFireZone_entered', '$STATION_NoFireZone_exited'), INFO, 'ship:nofire_zone', False),
        (
            ('$Police_StartScan', '$Police_ArrivedAtInvestigation', '$Police_ThankYouPassedStopAndSearch'),
            INFO, 'ship:police_scan', False,
        ),
    )

    # Routine NPC/docking chatter suppressed in normal mode.
    _RECEIVE_TEXT_SUPPRESS_PREFIXES: tuple[str, ...] = (
        '$COMMS_entered',
        '$STATION_docking_granted',
        '$STATION_docking_requested',
        '$STATION_docking_cancelled',
        '$STATION_docking_timeout',
        '$STATION_docking_denied;',
        '$DockingChatter_',
        '$Commuter_',
    )

    _VERBOSE_TOGGLE_IDS: frozenset[str] = frozenset(item[0] for item in _VERBOSE_ONLY_TOGGLES)
    _ALL_TOGGLES: tuple[tuple[str, str, str, str, str, str, int], ...] = _TOGGLE_STATES + _VERBOSE_ONLY_TOGGLES

    def __init__(self, engine: AccessibilityEngine) -> None:
        self.engine = engine
        self.exploration = ExplorationSpeech(engine)
        self._seeded_status = False
        self._prev_bools: dict[str, bool] = {}
        self._prev_pips: tuple[float, float, float] | None = None
        self._prev_fire_group: int | None = None
        self._prev_target_sig: tuple[Any, ...] | None = None
        self._target_locked: bool = False
        self._target_ship: str | None = None
        self._target_pilot: str | None = None
        self._target_rank: str | None = None
        self._target_faction: str | None = None
        self._target_legal: str | None = None
        self._target_bounty: int | None = None
        self._target_scan_stage: int | None = None
        self._target_shield_last_spoken: float | None = None
        self._target_shield_down_announced: bool = False
        self._target_hull_seen: bool = False
        self._target_hull_milestones_hit: set[int] = set()
        self._target_sub: str | None = None
        self._target_sub_last_spoken: float | None = None
        self._target_sub_down_announced: bool = False
        self._awaiting_location_after_load = False
        self._last_load_sig: tuple[Any, ...] | None = None
        self._last_location_sig: tuple[Any, ...] | None = None
        self._docking_phase: str | None = None
        self._docking_computer_active = False
        self._last_heat_warning_ts: str | None = None
        self._last_under_attack_ts: str | None = None
        self._heat_damage_count = 0
        self._last_uss_drop: tuple[str | None, str | None] | None = None
        self._last_destination_drop: str | None = None
        self._pending_jump_star: tuple[str, str] | None = None
        self._after_star_emergency_exit = False
        self._slot_modules: dict[str, dict[str, Any]] = {}
        self._prev_module_issues: set[str] = set()
        self._prev_interdicted = False
        self._post_interdiction_escape_armed = False
        self._suppress_next_fsd_charge_off = self._suppress_next_fsd_cooldown_on = False
        self._fuel_capacity: float | None = None
        self._fuel_full_announced: bool = False
        self._last_approached_settlement: str | None = None
        self._last_approached_settlement_ts: str | None = None
        self._settlement_docking_armed: bool = False
        self._last_touchdown_ts: str | None = None
        self._last_liftoff_ts: str | None = None
        self.post_jump_avoidance_enabled: bool = False
        self.seamless_post_jump_beacon: bool = False

    @property
    def last_approached_settlement(self) -> str | None:
        return self._last_approached_settlement

    @property
    def settlement_docking_armed(self) -> bool:
        return self._settlement_docking_armed

    def _clear_settlement_arm(self) -> None:
        self._settlement_docking_armed = False
        self._last_approached_settlement = None
        self._last_approached_settlement_ts = None

    def _reset_target_state(self) -> None:
        self._prev_target_sig = None
        self._target_locked = False
        self._target_ship = None
        self._target_pilot = None
        self._target_rank = None
        self._target_faction = None
        self._target_legal = None
        self._target_bounty = None
        self._target_scan_stage = None
        self._target_shield_last_spoken = None
        self._target_shield_down_announced = False
        self._target_hull_seen = False
        self._target_hull_milestones_hit.clear()
        self._target_sub = None
        self._target_sub_last_spoken = None
        self._target_sub_down_announced = False

    @staticmethod
    def _clean_target_str(*values: Any) -> str | None:
        for val in values:
            if isinstance(val, str):
                cleaned = val.strip()
                if cleaned and not cleaned.startswith('$'):
                    return cleaned
        return None

    @staticmethod
    def _format_repair_amount(val: float) -> str:
        rounded = round(val)
        if abs(val - rounded) < 0.05:
            return str(rounded)
        return f'{val:.1f}'

    def _is_missed_station_drop(self, btype: str | None, body_name: str | None) -> bool:
        dest_e = self.engine.read_state('navigation.destination')
        if dest_e.status not in ('current', 'last_known') or not isinstance(dest_e.value, str):
            return False
        dest = dest_e.value.strip()
        if not dest:
            return False
        if body_name:
            dest_cf = dest.casefold()
            body_cf = body_name.casefold()
            if dest_cf == body_cf or dest_cf.startswith(body_cf + ' '):
                return False
        if _NON_STATION_POI_RE.search(dest) and not re.search(r'\bring\s+station\b', dest, re.IGNORECASE):
            return False
        glide_e = self.engine.read_state('flight.glide_mode')
        in_glide = glide_e.status == 'current' and glide_e.value is True
        alt_e = self.engine.read_state('position.altitude')
        in_planetary_descent = alt_e.status == 'current' and isinstance(alt_e.value, (int, float))
        if _STATION_DEST_RE.search(dest):
            if btype == 'Planet' and in_glide:
                return False
            return True
        if btype == 'Planet' and not in_glide and not in_planetary_descent:
            return True
        return False

    def _current_fuel_percent(self) -> int | None:
        fuel_e = self.engine.read_state('fuel.main')
        cap = self._fuel_capacity
        if cap is None:
            cap_e = self.engine.read_state('ship.fuel_capacity')
            if cap_e.status in ('current', 'last_known') and isinstance(cap_e.value, (int, float)) and cap_e.value > 0:
                cap = float(cap_e.value)
        if (fuel_e.status in ('current', 'last_known')
                and isinstance(fuel_e.value, (int, float))
                and cap is not None and cap > 0):
            return max(0, min(100, round((float(fuel_e.value) / cap) * 100)))
        return None

    @staticmethod
    def _clean_item_name(raw_loc: Any, raw_id: Any, fallback: str | None = None) -> str:
        for val in (raw_loc, raw_id):
            if isinstance(val, str) and val.strip() and not val.strip().startswith('$'):
                return val.strip()
        if isinstance(raw_id, str) and raw_id.strip():
            cleaned = raw_id.strip().strip('$').removesuffix('_name;').removesuffix(';')
            return format_module_label({'Item': cleaned, 'Slot': cleaned})
        return fallback if fallback is not None else pick('항목', 'item')

    @staticmethod
    def _clean_sender(data: Mapping[str, Any]) -> str | None:
        for key in ('From_Localised', 'From'):
            val = data.get(key)
            if isinstance(val, str):
                cleaned = val.strip()
                if cleaned and not cleaned.startswith('$'):
                    return cleaned
        return None

    @classmethod
    def _format_receive_text(cls, data: Mapping[str, Any], raw_msg: str | None, *, allow_token_fallback: bool) -> str | None:
        loc_msg = data.get('Message_Localised')
        msg_text: str | None = None
        if isinstance(loc_msg, str):
            stripped = loc_msg.strip()
            if stripped and not stripped.startswith('$'):
                msg_text = stripped
        if msg_text is None and isinstance(raw_msg, str):
            stripped_raw = raw_msg.strip()
            if stripped_raw and not stripped_raw.startswith('$'):
                msg_text = stripped_raw
            elif allow_token_fallback and stripped_raw:
                msg_text = _humanize_enum_token(stripped_raw) or None
        if not msg_text:
            return None
        sender = cls._clean_sender(data)
        if sender and sender.casefold() not in msg_text.casefold():
            return f'{sender}: {msg_text}'
        return msg_text

    def reset(self) -> None:
        self._seeded_status = False
        self._prev_bools.clear()
        self._prev_pips = None
        self._prev_fire_group = None
        self._reset_target_state()
        self._awaiting_location_after_load = False
        self._last_load_sig = None
        self._last_location_sig = None
        self._docking_phase = None
        self._docking_computer_active = False
        self._last_heat_warning_ts = None
        self._last_under_attack_ts = None
        self._heat_damage_count = 0
        self._last_uss_drop = None
        self._last_destination_drop = None
        self._after_star_emergency_exit = False
        self._slot_modules.clear()
        self._prev_module_issues.clear()
        self._prev_interdicted = False
        self._post_interdiction_escape_armed = False
        self._suppress_next_fsd_charge_off = self._suppress_next_fsd_cooldown_on = False
        self._fuel_capacity = None
        self._fuel_full_announced = False
        self._clear_settlement_arm()
        self._last_touchdown_ts = None
        self._last_liftoff_ts = None

    def on_observation(self, obs: Observation | Mapping[str, Any], *, verbosity: str = 'normal') -> list[SpeechMessage]:
        source = obs.source if isinstance(obs, Observation) else obs.get('source') if isinstance(obs, Mapping) else None
        kind = obs.kind if isinstance(obs, Observation) else obs.get('kind') if isinstance(obs, Mapping) else None
        payload = obs.payload if isinstance(obs, Observation) else obs.get('payload', {}) if isinstance(obs, Mapping) else {}
        if self.engine.last_rejection is not None:
            return []
        if source == 'status':
            return self._on_status(verbosity=verbosity)
        if source == 'journal' and isinstance(payload, Mapping):
            return self._on_journal(kind, payload, verbosity=verbosity)
        return []

    def _on_status(self, *, verbosity: str) -> list[SpeechMessage]:
        read = self.engine.read_state
        ctx = read('context.vehicle')
        if ctx.status != 'current' or ctx.value not in {'ship', 'fighter', 'srv'}:
            return []
        messages: list[SpeechMessage] = []

        # Seed initial snapshot silently so startup does not spam every toggle.
        if not self._seeded_status:
            self._seeded_status = True
            for state_id, *_ in self._ALL_TOGGLES:
                e = read(state_id)
                if e.status == 'current' and type(e.value) is bool:
                    self._prev_bools[state_id] = e.value
            pips_e = read('controls.pips')
            if pips_e.status == 'current' and isinstance(pips_e.value, tuple):
                self._prev_pips = pips_e.value
            fg_e = read('controls.fire_group')
            if fg_e.status == 'current' and type(fg_e.value) is int:
                self._prev_fire_group = fg_e.value
            int_e = read('warning.interdicted')
            if int_e.status == 'current' and type(int_e.value) is bool:
                self._prev_interdicted = int_e.value
            return []

        int_e = read('warning.interdicted')
        if int_e.status == 'current' and type(int_e.value) is bool:
            if int_e.value and not self._prev_interdicted:
                # Priority 75 (< 80) queues cleanly right after status:interdicted (100) without interrupting it.
                messages.append(self.engine.make_message(
                    pick(
                        '인터딕션 감지, 파란 탈출 벡터를 따라가거나 X 키로 감속해 항복 후 도주하세요',
                        'Interdiction detected, align with the blue escape vector or press X to throttle down and submit',
                    ),
                    75, 'ship:interdiction_guidance', scope='status',
                ))
            self._prev_interdicted = int_e.value

        for state_id, on_ko, on_en, off_ko, off_en, key, prio in self._ALL_TOGGLES:
            e = read(state_id)
            if e.status != 'current' or type(e.value) is not bool:
                continue
            prev = self._prev_bools.get(state_id)
            self._prev_bools[state_id] = e.value
            if prev is None or prev == e.value:
                continue
            if state_id == 'flight.fsd_cooldown' and e.value is False and self._post_interdiction_escape_armed:
                self._post_interdiction_escape_armed = False
                self._suppress_next_fsd_cooldown_on = False
                messages.append(self.engine.make_message(
                    pick(
                        'FSD 냉각 완료, 지금 Ctrl+J 키로 도주할 수 있습니다',
                        'FSD cooldown complete, press Ctrl+J now to escape',
                    ),
                    WARNING, 'ship:interdiction_fsd_ready', scope='status',
                ))
                continue
            if state_id == 'flight.fsd_charging':
                if e.value is True: self._suppress_next_fsd_charge_off = False
                elif self._suppress_next_fsd_charge_off: self._suppress_next_fsd_charge_off = False; continue
            elif state_id == 'flight.fsd_cooldown':
                if e.value is True and self._suppress_next_fsd_cooldown_on: self._suppress_next_fsd_cooldown_on = False; continue
                if e.value is False: self._suppress_next_fsd_cooldown_on = False
            if state_id in self._VERBOSE_TOGGLE_IDS and verbosity != 'verbose':
                continue
            # In quiet mode, only speak high-priority shield/silent-running warnings.
            effective_prio = prio
            if state_id == 'vehicle.shields_up' and e.value is True:
                effective_prio = INFO
            if state_id == 'controls.silent_running' and e.value is False:
                effective_prio = FOCUS
            if verbosity == 'quiet' and effective_prio < WARNING:
                continue
            text = pick(on_ko, on_en) if e.value else pick(off_ko, off_en)
            if state_id == 'flight.fsd_charging' and e.value is True:
                hd_e = read('flight.fsd_hyperdrive_charging')
                if hd_e.status == 'current' and hd_e.value is True:
                    text = pick('성간 도약 충전 시작', 'Hyperspace jump charging')
            if state_id == 'flight.scooping_fuel':
                pct = self._current_fuel_percent()
                if pct is not None:
                    if e.value:
                        text = t('{base}, 현재 연료 {pct}%', '{base}, fuel {pct}%', base=text, pct=pct)
                    else:
                        text = t('{base}, 연료 {pct}%', '{base}, fuel {pct}%', base=text, pct=pct)
            messages.append(self.engine.make_message(text, effective_prio, key, scope='status'))

        pips_e = read('controls.pips')
        if pips_e.status == 'current' and isinstance(pips_e.value, tuple) and len(pips_e.value) == 3:
            if verbosity != 'quiet' and self._prev_pips is not None and pips_e.value != self._prev_pips:
                s, en, w = pips_e.value
                messages.append(self.engine.make_message(
                    t(
                        '전력 시스템 {s}, 엔진 {en}, 무기 {w}',
                        'Power systems {s}, engines {en}, weapons {w}',
                        s=_fmt_pip(s), en=_fmt_pip(en), w=_fmt_pip(w),
                    ),
                    FOCUS, 'ship:pips', scope='status',
                ))
            self._prev_pips = pips_e.value

        fg_e = read('controls.fire_group')
        if fg_e.status == 'current' and type(fg_e.value) is int:
            if verbosity != 'quiet' and self._prev_fire_group is not None and fg_e.value != self._prev_fire_group:
                messages.append(self.engine.make_message(
                    t('사격 그룹 {n}', 'Fire group {n}', n=fg_e.value + 1),
                    FOCUS, 'ship:fire_group', scope='status',
                ))
            self._prev_fire_group = fg_e.value

        return messages

    def _on_journal(self, event: str | None, data: Mapping[str, Any], *, verbosity: str) -> list[SpeechMessage]:
        messages = self.exploration.on_journal(event, data, verbosity=verbosity)
        if event == 'LoadGame':
            self._post_interdiction_escape_armed = False
            self._suppress_next_fsd_charge_off = self._suppress_next_fsd_cooldown_on = False
            self._after_star_emergency_exit = False
            self._last_destination_drop = None
            self._pending_jump_star = None
            self._heat_damage_count = 0
            self._prev_module_issues.clear()
            self._slot_modules.clear()
            self._reset_target_state()
            self._clear_settlement_arm()
            cap = data.get('FuelCapacity')
            if isinstance(cap, (int, float)) and cap > 0:
                self._fuel_capacity = float(cap)
            raw_mode = data.get('GameMode')
            mode_label = raw_mode.strip() if isinstance(raw_mode, str) and raw_mode.strip() else None
            sig = (data.get('timestamp'), mode_label)
            if sig != self._last_load_sig:
                self._last_load_sig = sig
                self._awaiting_location_after_load = True
                if verbosity != 'quiet':
                    text = (
                        t('{mode} 로딩 중입니다', 'Loading {mode}', mode=mode_label)
                        if mode_label
                        else pick('게임 로딩 중입니다', 'Loading game')
                    )
                    messages.append(self.engine.make_message(text, INFO, 'ship:load_game', scope='journal_event'))
        elif event in ('Died', 'Resurrect'):
            self._post_interdiction_escape_armed = False
            self._suppress_next_fsd_charge_off = self._suppress_next_fsd_cooldown_on = False
            self._after_star_emergency_exit = False
            self._last_destination_drop = None
            self._pending_jump_star = None
            self._docking_phase = None
            self._docking_computer_active = False
            self._heat_damage_count = 0
            self._prev_module_issues.clear()
            self._slot_modules.clear()
            self._reset_target_state()
            self._clear_settlement_arm()
        elif event == 'Loadout':
            cap = data.get('FuelCapacity')
            if isinstance(cap, dict) and isinstance(cap.get('Main'), (int, float)) and cap['Main'] > 0:
                self._fuel_capacity = float(cap['Main'])
            mods = data.get('Modules')
            if isinstance(mods, list):
                valid_mods = [m for m in mods if isinstance(m, dict)]
                self._slot_modules = {
                    str(m.get('Slot')).strip(): m
                    for m in valid_mods
                    if isinstance(m.get('Slot'), str) and m.get('Slot').strip()
                }
                disabled, damaged, _ = find_module_issues(valid_mods, damage_threshold=0.80)
                cur_issues = set(disabled) | set(damaged)
                if cur_issues and not cur_issues.issubset(self._prev_module_issues):
                    parts: list[str] = []
                    if disabled:
                        parts.append(t(
                            '비활성 모듈: {mods}',
                            'Disabled modules: {mods}',
                            mods=', '.join(disabled[:4]),
                        ))
                    if damaged:
                        parts.append(t(
                            '손상 모듈: {mods}',
                            'Damaged modules: {mods}',
                            mods=', '.join(damaged[:4]),
                        ))
                    messages.append(self.engine.make_message(
                        ', '.join(parts), WARNING, 'ship:module_status', scope='journal_event',
                    ))
                self._prev_module_issues = cur_issues
        elif event == 'Location':
            if self._awaiting_location_after_load:
                system = data.get('StarSystem')
                station = data.get('StationName')
                body = data.get('Body')
                sig = (data.get('timestamp'), system, station, body)
                self._awaiting_location_after_load = False
                if sig != self._last_location_sig:
                    self._last_location_sig = sig
                    if verbosity != 'quiet':
                        parts = [pick('조종석 진입 완료', 'Cockpit ready')]
                        if isinstance(system, str) and system.strip():
                            parts.append(system.strip())
                        if isinstance(station, str) and station.strip():
                            parts.append(station.strip())
                        elif isinstance(body, str) and body.strip() and body.strip() != (system.strip() if isinstance(system, str) else ''):
                            parts.append(body.strip())
                        messages.append(self.engine.make_message(
                            ', '.join(parts), FOCUS, 'ship:location_ready', scope='journal_event',
                        ))
        elif event == 'DockingRequested' and verbosity != 'quiet':
            messages.append(self.engine.make_message(
                pick('도킹을 요청했습니다', 'Docking requested'),
                INFO, 'ship:docking_requested', scope='journal_event',
            ))
        elif event == 'DockingGranted':
            self._docking_phase = 'approaching'
        elif event == 'Docked':
            self._docking_phase = None
            self._docking_computer_active = False
            self._after_star_emergency_exit = False
            self._last_destination_drop = None
            self._post_interdiction_escape_armed = False
            self._heat_damage_count = 0
            self._fuel_full_announced = False
            self._clear_settlement_arm()
            if data.get('ActiveFine') is True or data.get('Wanted') is True:
                messages.append(self.engine.make_message(
                    pick(
                        '익명 접근 상태입니다. 교신처 치안국에서 벌금 또는 현상금을 정산해야 정거장 서비스를 이용할 수 있습니다',
                        'Anonymous access active. Pay fines or bounties at Administrative Contact to restore station services',
                    ),
                    WARNING, 'ship:anonymous_access', scope='journal_event',
                ))
        elif event == 'Undocked':
            self._docking_phase = 'launching'
        elif event == 'DockingCancelled':
            self._docking_phase = None
            self._docking_computer_active = False
            if verbosity != 'quiet':
                messages.append(self.engine.make_message(
                    pick('도킹 요청이 취소됐습니다', 'Docking request cancelled'),
                    INFO, 'ship:docking_cancelled', scope='journal_event',
                ))
        elif event == 'DockingTimeout':
            self._docking_phase = None
            self._docking_computer_active = False
            messages.append(self.engine.make_message(
                pick('도킹 제한 시간이 만료됐습니다', 'Docking request timed out'),
                WARNING, 'ship:docking_timeout', scope='journal_event',
            ))
        elif event == 'Music':
            track = data.get('MusicTrack')
            if track == 'DockingComputer':
                if not self._docking_computer_active:
                    self._docking_computer_active = True
                    if verbosity != 'quiet':
                        msg = (
                            pick('자동 이륙 진행 중', 'Auto launch in progress')
                            if self._docking_phase == 'launching'
                            else pick('자동 도킹 컴퓨터 작동 시작', 'Auto docking engaged')
                        )
                        messages.append(self.engine.make_message(msg, FOCUS, 'ship:docking_computer', scope='journal_event'))
            elif self._docking_computer_active:
                self._docking_computer_active = False
                if self._docking_phase == 'launching':
                    self._docking_phase = None
                    if verbosity != 'quiet':
                        messages.append(self.engine.make_message(
                            pick('자동 이륙 완료, 조종 권한이 반환됐습니다', 'Auto launch complete, control returned'),
                            FOCUS, 'ship:docking_computer', scope='journal_event',
                        ))
                elif self._docking_phase == 'approaching' and track != 'Starport':
                    if verbosity != 'quiet':
                        messages.append(self.engine.make_message(
                            pick('자동 도킹이 중단됐습니다', 'Auto docking interrupted'),
                            WARNING, 'ship:docking_computer', scope='journal_event',
                        ))
        elif event in ('RefuelAll', 'RefuelPartial') and verbosity != 'quiet':
            messages.append(self.engine.make_message(
                pick('연료 보급 완료', 'Refueled'), FOCUS, 'ship:refuel', scope='journal_event',
            ))
        elif event in ('RepairAll', 'Repair'):
            self._prev_module_issues.clear()
            self._heat_damage_count = 0
            if verbosity != 'quiet':
                messages.append(self.engine.make_message(
                    pick('수리 완료', 'Repaired'), FOCUS, 'ship:repair', scope='journal_event',
                ))
        elif event == 'RebootRepair':
            self._prev_module_issues.clear()
            self._heat_damage_count = 0
            slot_map: dict[str, dict[str, Any]] = dict(self._slot_modules)
            if not slot_map:
                mod_snap = self.engine.companion_snapshot('ModulesInfo')
                if isinstance(mod_snap, Mapping) and isinstance(mod_snap.get('Modules'), list):
                    for m in mod_snap['Modules']:
                        if isinstance(m, dict) and isinstance(m.get('Slot'), str) and m['Slot'].strip():
                            slot_map[m['Slot'].strip()] = m
            raw_slots = data.get('Modules')
            repaired_names = [
                format_module_label(s, slot_map)
                for s in (raw_slots if isinstance(raw_slots, list) else ())
                if isinstance(s, str) and s.strip()
            ]
            if repaired_names:
                text = t(
                    '재부팅 수리 완료, {mods} 복구',
                    'Reboot and repair complete, restored {mods}',
                    mods=', '.join(repaired_names[:6]),
                )
            else:
                text = pick('재부팅 수리 완료', 'Reboot and repair complete')
            messages.append(self.engine.make_message(text, FOCUS, 'ship:reboot_repair', scope='journal_event'))
        elif event == 'AfmuRepairs':
            self._prev_module_issues.clear()
            raw_mod = data.get('Module_Localised') or data.get('Module')
            if isinstance(raw_mod, str) and raw_mod.strip():
                mod_clean = raw_mod.strip().strip('$').removesuffix('_name;').removesuffix(';')
                mod_label = raw_mod.strip() if not raw_mod.strip().startswith('$') else format_module_label({'Item': mod_clean, 'Slot': mod_clean})
            else:
                mod_label = pick('모듈', 'module')
            hp = data.get('Health')
            hp_s = f' {round(hp * 100)}%' if isinstance(hp, (int, float)) and 0 <= hp <= 1 else ''
            if data.get('FullyRepaired') is True:
                text = t(
                    'AFMU 수리 완료, {mod}{hp}',
                    'AFMU repair complete, {mod}{hp}',
                    mod=mod_label, hp=hp_s,
                )
            else:
                text = t(
                    'AFMU 수리, {mod}{hp}',
                    'AFMU repairing {mod}{hp}',
                    mod=mod_label, hp=hp_s,
                )
            messages.append(self.engine.make_message(text, FOCUS, 'ship:afmu_repair', scope='journal_event'))
        elif event == 'RepairDrone':
            parts: list[str] = []
            hull_rep = data.get('HullRepaired')
            if isinstance(hull_rep, (int, float)) and hull_rep > 0:
                parts.append(t(
                    '선체 {val}',
                    'hull {val}',
                    val=self._format_repair_amount(float(hull_rep)),
                ))
            cockpit_rep = data.get('CockpitRepaired')
            if isinstance(cockpit_rep, (int, float)) and cockpit_rep > 0:
                parts.append(t(
                    '캐노피 {val}',
                    'cockpit {val}',
                    val=self._format_repair_amount(float(cockpit_rep)),
                ))
            corr_rep = data.get('CorrosionRepaired')
            if isinstance(corr_rep, (int, float)) and corr_rep > 0:
                parts.append(pick('부식 제거', 'corrosion cleared'))
            text = (
                t('수리 림펫 완료, {details}', 'Repair limpet complete, {details}', details=', '.join(parts))
                if parts
                else pick('수리 림펫 완료', 'Repair limpet complete')
            )
            messages.append(self.engine.make_message(text, FOCUS, 'ship:repair_drone', scope='journal_event'))
        elif event == 'BuyAmmo' and verbosity != 'quiet':
            messages.append(self.engine.make_message(
                pick('탄약 보충 완료', 'Ammo restocked'), FOCUS, 'ship:restock', scope='journal_event',
            ))
        elif event == 'FSDTarget' and verbosity != 'quiet':
            name = data.get('Name')
            star = data.get('StarClass')
            rem = data.get('RemainingJumpsInRoute')
            if isinstance(name, str) and name.strip():
                parts = [t('다음 도약 {name}', 'Next jump {name}', name=name.strip())]
                if isinstance(star, str) and star.strip():
                    scoopable = star.strip().split('_', 1)[0].upper() in SCOOPABLE_STAR_CLASSES
                    scoop = pick('연료 보충 가능', 'scoopable') if scoopable else pick('연료 보충 불가', 'not scoopable')
                    parts.append(t('{star}형 항성, {scoop}', 'Class {star} star, {scoop}', star=star.strip(), scoop=scoop))
                if type(rem) is int and rem >= 0:
                    parts.append(t('남은 도약 {rem}회', '{jumps} remaining', rem=rem, jumps=plural_en(rem, 'jump')))
                messages.append(self.engine.make_message(', '.join(parts), INFO, 'ship:fsd_target', scope='journal_event'))
        elif event == 'ShipTargeted':
            locked = data.get('TargetLocked') is True
            if not locked:
                was_locked = self._target_locked
                self._reset_target_state()
                self._prev_target_sig = (False,)
                if verbosity != 'quiet' and was_locked:
                    messages.append(self.engine.make_message(
                        pick('표적 해제', 'Target cleared'), INFO, 'ship:target', scope='journal_event',
                    ))
            else:
                ship = self._clean_target_str(data.get('Ship_Localised'), data.get('Ship'))
                pilot = self._clean_target_str(data.get('PilotName_Localised'), data.get('PilotName'))
                rank = self._clean_target_str(data.get('PilotRank'))
                faction = self._clean_target_str(data.get('Faction'))
                legal = self._clean_target_str(data.get('LegalStatus'))
                raw_bounty = data.get('Bounty')
                bounty = int(round(raw_bounty)) if isinstance(raw_bounty, (int, float)) and raw_bounty > 0 else None
                scan_stage = data.get('ScanStage') if type(data.get('ScanStage')) is int else None
                shield = float(data['ShieldHealth']) if type(data.get('ShieldHealth')) in (int, float) else None
                hull = float(data['HullHealth']) if type(data.get('HullHealth')) in (int, float) else None
                sub = self._clean_target_str(data.get('Subsystem_Localised'), data.get('Subsystem'))
                sub_hp = float(data['SubsystemHealth']) if type(data.get('SubsystemHealth')) in (int, float) else None

                payload_sig = (
                    True, ship, pilot, rank, faction, legal, bounty, scan_stage,
                    round(shield, 1) if shield is not None else None,
                    round(hull, 1) if hull is not None else None,
                    sub,
                    round(sub_hp, 1) if sub_hp is not None else None,
                )
                if payload_sig == self._prev_target_sig:
                    return messages
                self._prev_target_sig = payload_sig

                is_new_target = (
                    not self._target_locked
                    or ship != self._target_ship
                    or (self._target_pilot is not None and pilot is not None and pilot != self._target_pilot)
                    or (scan_stage is not None and self._target_scan_stage is not None and scan_stage < self._target_scan_stage)
                )

                if is_new_target:
                    self._target_locked = True
                    self._target_ship = ship
                    self._target_pilot = pilot
                    self._target_rank = rank
                    self._target_faction = faction
                    self._target_legal = legal
                    self._target_bounty = bounty
                    self._target_scan_stage = scan_stage
                    self._target_shield_last_spoken = shield
                    self._target_shield_down_announced = (shield is not None and shield <= 0.5)
                    self._target_hull_seen = hull is not None
                    self._target_hull_milestones_hit = (
                        {m for m in _TARGET_HULL_MILESTONES if hull <= m}
                        if hull is not None
                        else set()
                    )
                    self._target_sub = sub
                    self._target_sub_last_spoken = sub_hp
                    self._target_sub_down_announced = (sub_hp is not None and sub_hp <= 0.5)

                    if verbosity != 'quiet':
                        parts = [
                            t('표적 {ship}', 'Target {ship}', ship=ship)
                            if ship
                            else pick('표적 잠금', 'Target locked')
                        ]
                        if verbosity == 'verbose' and pilot:
                            parts.append(pilot)
                        if rank:
                            parts.append(rank)
                        if legal:
                            parts.append(legal)
                        if bounty:
                            parts.append(t('현상금 {amt}', 'Bounty {amt}', amt=format_credits(bounty)))
                        if verbosity == 'verbose' and faction:
                            parts.append(faction)
                        if shield is not None:
                            if shield <= 0.5:
                                parts.append(pick('보호막 해제', 'Shields down'))
                            else:
                                parts.append(t('보호막 {pct}퍼센트', 'Shields {pct}%', pct=round(shield)))
                        if hull is not None:
                            parts.append(t('선체 {pct}퍼센트', 'Hull {pct}%', pct=round(hull)))
                        if sub:
                            hp_str = (
                                t(' {pct}퍼센트', ' {pct}%', pct=round(sub_hp))
                                if sub_hp is not None
                                else ''
                            )
                            parts.append(t('서브시스템 {sub}{hp}', 'Subsystem {sub}{hp}', sub=sub, hp=hp_str))
                        messages.append(self.engine.make_message(
                            ', '.join(parts), FOCUS, 'ship:target', scope='journal_event',
                        ))
                else:
                    # Same target: check subsystem switch, ScanStage reveals, and shield/hull/subsystem drops.
                    if scan_stage is not None:
                        self._target_scan_stage = scan_stage

                    sub_changed = sub != self._target_sub
                    if sub_changed:
                        self._target_sub = sub
                        self._target_sub_last_spoken = sub_hp
                        self._target_sub_down_announced = (sub_hp is not None and sub_hp <= 0.5)
                        if sub and verbosity != 'quiet':
                            hp_str = (
                                t(' {pct}퍼센트', ' {pct}%', pct=round(sub_hp))
                                if sub_hp is not None
                                else ''
                            )
                            messages.append(self.engine.make_message(
                                t('서브시스템 {sub}{hp}', 'Subsystem {sub}{hp}', sub=sub, hp=hp_str),
                                FOCUS, 'ship:target', scope='journal_event',
                            ))

                    reveal_parts: list[str] = []
                    if pilot and pilot != self._target_pilot:
                        self._target_pilot = pilot
                        if verbosity == 'verbose' or not rank:
                            reveal_parts.append(pilot)
                    if rank and rank != self._target_rank:
                        self._target_rank = rank
                        reveal_parts.append(rank)
                    if legal and legal != self._target_legal:
                        self._target_legal = legal
                        reveal_parts.append(legal)
                    if bounty and bounty != self._target_bounty:
                        self._target_bounty = bounty
                        reveal_parts.append(t('현상금 {amt}', 'Bounty {amt}', amt=format_credits(bounty)))
                    if faction and faction != self._target_faction:
                        self._target_faction = faction
                        if verbosity == 'verbose':
                            reveal_parts.append(faction)

                    health_parts: list[str] = []
                    # Shield tracking (initial reveal vs live drop/down/restore)
                    if shield is not None:
                        if self._target_shield_last_spoken is None:
                            self._target_shield_last_spoken = shield
                            self._target_shield_down_announced = (shield <= 0.5)
                            if shield <= 0.5:
                                reveal_parts.append(pick('보호막 해제', 'Shields down'))
                            else:
                                reveal_parts.append(t('보호막 {pct}%', 'Shields {pct}%', pct=round(shield)))
                        elif shield <= 0.5 and not self._target_shield_down_announced:
                            self._target_shield_down_announced = True
                            self._target_shield_last_spoken = 0.0
                            health_parts.append(pick('표적 보호막 해제', 'Target shields down'))
                        elif shield > 5.0 and self._target_shield_down_announced:
                            self._target_shield_down_announced = False
                            self._target_shield_last_spoken = shield
                            health_parts.append(t('표적 보호막 재생 {pct}%', 'Target shields restored {pct}%', pct=round(shield)))
                        elif self._target_shield_last_spoken - shield >= _TARGET_HEALTH_STEP_PCT and shield > 0.5:
                            self._target_shield_last_spoken = shield
                            health_parts.append(t('표적 보호막 {pct}%', 'Target shields {pct}%', pct=round(shield)))
                        elif shield > self._target_shield_last_spoken + 10.0:
                            self._target_shield_last_spoken = shield

                    # Hull tracking (initial reveal vs milestone crossings 75/50/25/10%)
                    if hull is not None:
                        if not self._target_hull_seen:
                            self._target_hull_seen = True
                            self._target_hull_milestones_hit = {m for m in _TARGET_HULL_MILESTONES if hull <= m}
                            reveal_parts.append(t('선체 {pct}%', 'Hull {pct}%', pct=round(hull)))
                        else:
                            crossed = [
                                m for m in _TARGET_HULL_MILESTONES
                                if hull <= m and m not in self._target_hull_milestones_hit
                            ]
                            if crossed:
                                lowest = min(crossed)
                                for m in _TARGET_HULL_MILESTONES:
                                    if m >= lowest:
                                        self._target_hull_milestones_hit.add(m)
                                health_parts.append(t('표적 선체 {pct}%', 'Target hull {pct}%', pct=round(hull)))

                    # Subsystem health drops (same subsystem)
                    if not sub_changed and sub and sub_hp is not None:
                        if self._target_sub_last_spoken is None:
                            self._target_sub_last_spoken = sub_hp
                            self._target_sub_down_announced = (sub_hp <= 0.5)
                        elif sub_hp <= 0.5 and not self._target_sub_down_announced:
                            self._target_sub_down_announced = True
                            self._target_sub_last_spoken = 0.0
                            health_parts.append(t('{sub} 무력화', '{sub} disabled', sub=sub))
                        elif self._target_sub_last_spoken - sub_hp >= _TARGET_HEALTH_STEP_PCT and sub_hp > 0.5:
                            self._target_sub_last_spoken = sub_hp
                            health_parts.append(t('{sub} {pct}%', '{sub} {pct}%', sub=sub, pct=round(sub_hp)))
                        elif sub_hp > self._target_sub_last_spoken + 10.0:
                            self._target_sub_last_spoken = sub_hp

                    if verbosity != 'quiet':
                        if reveal_parts:
                            messages.append(self.engine.make_message(
                                ', '.join(reveal_parts), FOCUS, 'ship:target_scan', scope='journal_event',
                            ))
                        if health_parts:
                            messages.append(self.engine.make_message(
                                ', '.join(health_parts), FOCUS, 'ship:target_health', scope='journal_event',
                            ))
        elif event == 'HullDamage':
            health = data.get('Health')
            if type(health) in (int, float) and 0 <= health <= 1:
                messages.append(self.engine.make_message(
                    t('선체 손상, 잔량 {pct}퍼센트', 'Hull damage, {pct}% remaining', pct=round(health * 100)),
                    WARNING, 'ship:hull_damage', scope='journal_event',
                ))
        elif event == 'HeatWarning':
            ts = str(data.get('timestamp') or '')
            if ts != self._last_heat_warning_ts:
                self._last_heat_warning_ts = ts
                # Factual by default; the cause/remedy hint is verbose-only detail.
                text = (
                    pick(
                        '과열 경고, 항성과의 거리와 속도가 열을 높입니다',
                        'Heat warning, star proximity and speed raise heat',
                    )
                    if verbosity == 'verbose'
                    else pick('과열 경고', 'Heat warning')
                )
                messages.append(self.engine.make_message(
                    text, WARNING, 'ship:heat_warning', scope='journal_event',
                ))
        elif event == 'HeatDamage':
            self._heat_damage_count += 1
            if self._heat_damage_count == 2:
                text = pick(
                    '과열 손상이 지속되고 있습니다, 모듈 비활성 여부를 확인하세요',
                    'Ongoing heat damage, check for disabled modules',
                )
            else:
                text = pick('과열 손상이 발생하고 있습니다', 'Taking heat damage')
            messages.append(self.engine.make_message(text, WARNING, 'ship:heat_damage', scope='journal_event'))
        elif event == 'CockpitBreached':
            messages.append(self.engine.make_message(
                pick(
                    '조종석 캐노피 파손, 비상 산소 작동 중, 즉시 정거장으로 귀환하세요',
                    'Cockpit canopy breached, emergency oxygen active, return to a station immediately',
                ),
                WARNING, 'ship:cockpit_breached', scope='journal_event',
            ))
        elif event == 'UnderAttack':
            target = data.get('Target')
            ts = str(data.get('timestamp') or '')
            if target in (None, 'You', 'Mothership') and ts != self._last_under_attack_ts:
                self._last_under_attack_ts = ts
                messages.append(self.engine.make_message(
                    pick('피격 경고', 'Under attack'), WARNING, 'ship:under_attack', scope='journal_event',
                ))
        elif event == 'Scanned' and verbosity != 'quiet':
            raw_stype = str(data.get('ScanType') or '').strip()
            scan_label = self._SCAN_TYPE_LABELS.get(raw_stype.lower()) or _humanize_enum_token(raw_stype)
            text = (
                t('{scan} 스캔 감지', '{scan} scan detected', scan=scan_label)
                if scan_label
                else pick('함선 스캔 감지', 'Ship scan detected')
            )
            messages.append(self.engine.make_message(text, FOCUS, 'ship:scanned', scope='journal_event'))
        elif event == 'EscapeInterdiction':
            self._post_interdiction_escape_armed = False
            messages.append(self.engine.make_message(
                pick('인터딕션 회피 완료', 'Interdiction evaded'),
                FOCUS, 'ship:interdiction_result', scope='journal_event',
            ))
        elif event == 'Interdicted':
            self._post_interdiction_escape_armed = True
            self._suppress_next_fsd_charge_off = self._suppress_next_fsd_cooldown_on = False
            if data.get('Submitted') is True:
                text = pick(
                    '인터딕션 항복, 슈퍼크루즈 이탈. 짧은 FSD 냉각 동안 부스트하며 냉각 완료 즉시 도주하세요',
                    'Submitted to interdiction, dropped from Supercruise. Boost during the short FSD cooldown and jump once ready',
                )
            else:
                text = pick(
                    '인터딕션에 걸려 이탈했습니다, 방어 전력으로 돌리고 부스트하며 FSD 냉각을 기다리세요',
                    'Interdicted and dropped from Supercruise. Put pips to systems, boost, and wait for FSD cooldown',
                )
            messages.append(self.engine.make_message(text, WARNING, 'ship:interdiction_result', scope='journal_event'))
        elif event == 'MissionRedirected' and verbosity != 'quiet':
            dest_station = data.get('NewDestinationStation')
            dest_sys = data.get('NewDestinationSystem')
            dest_parts = [p.strip() for p in (dest_sys, dest_station) if isinstance(p, str) and p.strip()]
            text = (
                t('미션 목적지 변경, {dest}', 'Mission destination updated, {dest}', dest=', '.join(dest_parts))
                if dest_parts
                else pick('미션 목적지가 변경됐습니다', 'Mission destination updated')
            )
            messages.append(self.engine.make_message(text, FOCUS, 'ship:mission_redirected', scope='journal_event'))
        elif event == 'StartJump':
            jtype = data.get('JumpType')
            if jtype == 'Hyperspace':
                sys_name = data.get('StarSystem')
                star = data.get('StarClass')
                self._pending_jump_star = (
                    (sys_name.strip(), star.strip())
                    if isinstance(sys_name, str) and sys_name.strip() and isinstance(star, str) and star.strip()
                    else None
                )
            if verbosity != 'quiet' and jtype == 'Hyperspace':
                lead = (
                    t('{sys} 성간 도약 시작', 'Jumping to {sys}', sys=sys_name.strip())
                    if isinstance(sys_name, str) and sys_name.strip()
                    else pick('성간 도약 시작', 'Hyperspace jump initiated')
                )
                parts = [lead]
                if isinstance(star, str) and star.strip():
                    scoopable = star.strip().split('_', 1)[0].upper() in SCOOPABLE_STAR_CLASSES
                    scoop = pick('연료 보충 가능', 'scoopable') if scoopable else pick('연료 보충 불가', 'not scoopable')
                    parts.append(t('{star}형 항성, {scoop}', 'Class {star} star, {scoop}', star=star.strip(), scoop=scoop))
                messages.append(self.engine.make_message(', '.join(parts), FOCUS, 'ship:start_jump', scope='journal_event'))
            elif verbosity != 'quiet' and jtype == 'Supercruise':
                messages.append(self.engine.make_message(
                    pick('슈퍼크루즈 전환 시작', 'Entering Supercruise'),
                    INFO, 'ship:start_jump', scope='journal_event',
                ))
        elif event == 'USSDrop':
            uss_name = data.get('USSType_Localised') or data.get('USSType')
            label = uss_name.strip() if isinstance(uss_name, str) and uss_name.strip() and not uss_name.strip().startswith('$') else None
            self._last_uss_drop = (str(data.get('timestamp') or ''), label)
        elif event == 'SupercruiseDestinationDrop':
            # Official proof that the drop was a locked destination drop (station/signal),
            # as opposed to an unlocked "dropping at current location" exit.
            drop_type = data.get('Type_Localised') or data.get('Type')
            self._last_destination_drop = drop_type.strip() if isinstance(drop_type, str) else ''
        elif event == 'SupercruiseEntry':
            self._last_uss_drop = None
            self._last_destination_drop = None
            self._post_interdiction_escape_armed = False
            self._clear_settlement_arm()
            was_star_exit = self._after_star_emergency_exit
            self._after_star_emergency_exit = False
            overheating_e = self.engine.read_state('warning.overheating')
            is_overheating = state_entry_value(overheating_e) is True
            # Factual state only; the throttle hint is verbose-only detail.
            hint = (
                pick(', 스로틀을 올리면 항성에서 더 빨리 멀어집니다', ', throttling up clears the star faster')
                if verbosity == 'verbose' else ''
            )
            if was_star_exit and is_overheating:
                messages.append(self.engine.make_message(
                    pick('항성 이탈 후 슈퍼크루즈 진입, 과열 상태', 'Supercruise entered after star drop, overheating') + hint,
                    WARNING, 'ship:star_escape_supercruise:hot', scope='journal_event',
                ))
            elif was_star_exit:
                messages.append(self.engine.make_message(
                    pick('항성 이탈 후 슈퍼크루즈 진입', 'Supercruise entered after star drop') + hint,
                    WARNING, 'ship:star_escape_supercruise', scope='journal_event',
                ))
            elif is_overheating:
                messages.append(self.engine.make_message(
                    pick('과열 상태로 슈퍼크루즈 진입', 'Entered Supercruise while overheating') + hint,
                    WARNING, 'ship:star_escape_supercruise:hot', scope='journal_event',
                ))
        elif event == 'SupercruiseExit':
            self._suppress_next_fsd_charge_off = self._suppress_next_fsd_cooldown_on = False
            body = data.get('Body')
            body_name = body.strip() if isinstance(body, str) and body.strip() else None
            btype = data.get('BodyType')
            uss_drop = self._last_uss_drop
            self._last_uss_drop = None
            destination_drop = self._last_destination_drop
            self._last_destination_drop = None
            if uss_drop is not None and btype != 'Station':
                self._after_star_emergency_exit = False
                uss_label = uss_drop[1]
                if verbosity != 'quiet':
                    text = (
                        t('{label} 신호원 구역 진입', 'Entered {label} signal source', label=uss_label)
                        if uss_label
                        else pick('신호원 구역 진입', 'Entered signal source')
                    )
                    messages.append(self.engine.make_message(text, FOCUS, 'ship:supercruise_exit_detail', scope='journal_event'))
            elif btype == 'Station' and destination_drop is None:
                # SupercruiseExit names the nearest body even when the drop was unlocked
                # ("No destination lock, dropping at current location"), possibly hundreds of km
                # outside the station instance. Without SupercruiseDestinationDrop, never claim arrival.
                self._after_star_emergency_exit = False
                text = (
                    t(
                        '목적지 잠금 없이 일반 공간 이탈, {body} 정거장 구역 밖',
                        'Dropped to normal space without destination lock, outside {body} station zone',
                        body=body_name,
                    )
                    if body_name
                    else pick(
                        '목적지 잠금 없이 일반 공간 이탈, 정거장 구역 밖',
                        'Dropped to normal space without destination lock, outside station zone',
                    )
                )
                messages.append(self.engine.make_message(text, WARNING, 'ship:supercruise_exit_detail', scope='journal_event'))
            elif btype == 'Station':
                self._after_star_emergency_exit = False
                text = (
                    t(
                        '{body} 정거장 구역 도착, 도킹 요청 가능 거리 7.5킬로미터',
                        'Arrived at {body} station zone, docking request range 7.5 km',
                        body=body_name,
                    )
                    if body_name
                    else pick(
                        '정거장 구역 도착, 도킹 요청 가능 거리 7.5킬로미터',
                        'Arrived at station zone, docking request range 7.5 km',
                    )
                )
                messages.append(self.engine.make_message(text, FOCUS, 'ship:supercruise_exit_detail', scope='journal_event'))
            elif btype == 'Star' and destination_drop and destination_drop != body_name:
                # A locked drop beside the star, such as the Nav Beacon, is a normal arrival.
                self._after_star_emergency_exit = False
                if verbosity != 'quiet' and not destination_drop.startswith('$'):
                    messages.append(self.engine.make_message(
                        t('{place} 도착', 'Arrived at {place}', place=destination_drop),
                        FOCUS, 'ship:supercruise_exit_detail', scope='journal_event'))
            elif btype == 'Star':
                self._after_star_emergency_exit = True
                text = (
                    t('{body} 항성 근접 비상 이탈', 'Emergency drop near star {body}', body=body_name)
                    if body_name
                    else pick('항성 근접 비상 이탈', 'Emergency drop near star')
                )
                if verbosity == 'verbose':
                    text += pick(
                        ', 정지 후 항성을 등지면 다시 슈퍼크루즈에 진입할 수 있습니다',
                        ', stopping and facing away from the star allows Supercruise re-entry',
                    )
                messages.append(self.engine.make_message(text, WARNING, 'ship:supercruise_exit_detail', scope='journal_event'))
            elif btype in ('Planet', 'PlanetaryRing', 'SmallBody'):
                self._after_star_emergency_exit = False
                if self._is_missed_station_drop(btype, body_name):
                    text = (
                        t(
                            '{body} 천체 근처 일반 우주 이탈, 정거장 구역이 아닙니다',
                            'Dropped into normal space near {body}, not at station instance',
                            body=body_name,
                        )
                        if body_name
                        else pick(
                            '천체 근처 일반 우주 이탈, 정거장 구역이 아닙니다',
                            'Dropped into normal space near body, not at station instance',
                        )
                    )
                    messages.append(self.engine.make_message(text, WARNING, 'ship:supercruise_exit_detail', scope='journal_event'))
                elif verbosity != 'quiet':
                    text = (
                        t(
                            '{body} 천체 근처 일반 우주 진입',
                            'Dropped into normal space near {body}',
                            body=body_name,
                        )
                        if body_name
                        else pick(
                            '천체 근처 일반 우주 진입',
                            'Dropped into normal space near body',
                        )
                    )
                    messages.append(self.engine.make_message(text, INFO, 'ship:supercruise_exit_detail', scope='journal_event'))
            elif body_name and verbosity != 'quiet':
                self._after_star_emergency_exit = False
                messages.append(self.engine.make_message(
                    t('{body} 구역 진입', 'Entered {body} instance', body=body_name),
                    INFO, 'ship:supercruise_exit_detail', scope='journal_event',
                ))
            else:
                self._after_star_emergency_exit = False
        elif event == 'FSDJump':
            self._after_star_emergency_exit = False
            self._last_destination_drop = None
            self._post_interdiction_escape_armed = False
            self._clear_settlement_arm()
            if verbosity == 'quiet':
                return messages
            parts = [format_post_jump_arrival_lead(self.post_jump_avoidance_enabled, self.seamless_post_jump_beacon)]
            fuel = data.get('FuelLevel')
            if isinstance(fuel, (int, float)):
                if self._fuel_capacity and self._fuel_capacity > 0:
                    pct = max(0, min(100, round((fuel / self._fuel_capacity) * 100)))
                    parts.append(t('연료 {pct}%', 'Fuel {pct}%', pct=pct))
                else:
                    parts.append(t('연료 {fuel:.1f}톤', 'Fuel {fuel:.1f} tons', fuel=fuel))
            nav = self.engine.companion_snapshot('NavRoute')
            route = nav.get('Route') if isinstance(nav, dict) else None
            cur_sys = data.get('StarSystem')
            if isinstance(route, list) and isinstance(cur_sys, str):
                for idx, entry in enumerate(route):
                    if isinstance(entry, dict) and entry.get('StarSystem') == cur_sys:
                        if idx + 1 < len(route) and isinstance(route[idx + 1], dict):
                            nxt = route[idx + 1].get('StarSystem')
                            rem = len(route) - 1 - idx
                            if isinstance(nxt, str) and nxt.strip():
                                parts.append(t(
                                    '다음 경유지 {nxt}, 남은 {rem}회',
                                    'Next hop {nxt}, {jumps} remaining',
                                    nxt=nxt.strip(), rem=rem, jumps=plural_en(rem, 'jump'),
                                ))
                        else:
                            parts.append(pick(
                                '최종 목적지 성계 도착. 성계 안의 정거장으로 가려면 내비게이션 패널에서 목표로 지정하세요',
                                'Arrived at final destination system. To fly to a station here, target it in the Navigation panel',
                            ))
                        break
            self._suppress_next_fsd_charge_off = self._suppress_next_fsd_cooldown_on = True
            safety_msg = self.engine.make_message(', '.join(parts), FOCUS, 'ship:fsd_arrival_safety', scope='journal_event')
            pending_star, self._pending_jump_star = self._pending_jump_star, None
            overview = format_system_overview(data, star_class=resolve_arrival_star_class(data, pending_star))
            if self.post_jump_avoidance_enabled:
                if overview: messages.append(self.engine.make_message(overview, FOCUS + 1, 'ship:fsd_system_overview', scope='journal_event'))
                messages.append(safety_msg)
            else:
                messages.append(safety_msg)
                if overview: messages.append(self.engine.make_message(overview, INFO, 'ship:fsd_system_overview', scope='journal_event'))
        elif event == 'NavRoute':
            nav = self.engine.companion_snapshot('NavRoute')
            route = data.get('Route') if isinstance(data.get('Route'), list) else (
                nav.get('Route') if isinstance(nav, dict) else None
            )
            if isinstance(route, list) and len(route) >= 2:
                dest_entry = route[-1] if isinstance(route[-1], dict) else {}
                next_entry = route[1] if isinstance(route[1], dict) else {}
                dest = dest_entry.get('StarSystem')
                nxt = next_entry.get('StarSystem')
                hops = len(route) - 1
                if isinstance(dest, str) and dest.strip():
                    dest_s = dest.strip()
                    route_parts = [
                        t(
                            '경로 설정 완료, 목적지 성계 {dest}, {hops}회 점프',
                            'Route plotted to star system {dest}, {jumps}',
                            dest=dest_s, hops=hops, jumps=plural_en(hops, 'jump'),
                        )
                    ]
                    if hops >= 2 and isinstance(nxt, str) and nxt.strip() and nxt.strip() != dest_s:
                        route_parts.append(t('다음 경유지 {nxt}', 'Next hop {nxt}', nxt=nxt.strip()))
                    messages.append(self.engine.make_message(
                        ', '.join(route_parts), FOCUS, 'ship:nav_route_plotted', scope='journal_event',
                    ))
            else:
                messages.append(self.engine.make_message(
                    pick('경로 설정 완료', 'Route plotted'),
                    FOCUS, 'ship:nav_route_plotted', scope='journal_event',
                ))
        elif event == 'NavRouteClear':
            messages.append(self.engine.make_message(
                pick('항로가 해제되었습니다', 'Route cleared'),
                INFO, 'ship:nav_route_cleared', scope='journal_event',
            ))
        elif event == 'ApproachBody' and verbosity != 'quiet':
            body = data.get('Body')
            if isinstance(body, str) and body.strip():
                messages.append(self.engine.make_message(
                    t('{body} 궤도 진입', 'Approaching {body} orbit', body=body.strip()),
                    INFO, 'ship:approach_body', scope='journal_event',
                ))
        elif event == 'LeaveBody':
            self._clear_settlement_arm()
            if verbosity != 'quiet':
                body = data.get('Body')
                if isinstance(body, str) and body.strip():
                    messages.append(self.engine.make_message(
                        t('{body} 궤도 이탈', 'Leaving {body} orbit', body=body.strip()),
                        INFO, 'ship:leave_body', scope='journal_event',
                    ))
        elif event == 'ApproachSettlement':
            ts = str(data.get('timestamp') or '')
            name = self._clean_target_str(data.get('Name_Localised'), data.get('Name'))
            is_dup = (
                (ts and ts == self._last_approached_settlement_ts and name == self._last_approached_settlement)
                or (self._settlement_docking_armed and name is not None and name == self._last_approached_settlement)
            )
            self._last_approached_settlement = name
            self._last_approached_settlement_ts = ts or None
            self._settlement_docking_armed = True
            if not is_dup and verbosity != 'quiet':
                text = (
                    t('{name} 정착지 접근', 'Approaching settlement {name}', name=name)
                    if name
                    else pick('정착지 접근', 'Approaching settlement')
                )
                messages.append(self.engine.make_message(text, FOCUS, 'ship:approach_settlement', scope='journal_event'))
        elif event == 'Touchdown':
            self._settlement_docking_armed = False
            ts = str(data.get('timestamp') or '')
            if not (ts and ts == self._last_touchdown_ts):
                if ts:
                    self._last_touchdown_ts = ts
                if verbosity != 'quiet':
                    if data.get('PlayerControlled') is False:
                        text = pick('호출한 함선이 지표면에 착륙했습니다', 'Recalled ship has landed')
                    else:
                        text = pick('지표면 착륙 완료', 'Touchdown on surface')
                    messages.append(self.engine.make_message(text, FOCUS, 'ship:touchdown', scope='journal_event'))
        elif event == 'Liftoff':
            ts = str(data.get('timestamp') or '')
            if not (ts and ts == self._last_liftoff_ts):
                if ts:
                    self._last_liftoff_ts = ts
                if verbosity != 'quiet':
                    if data.get('PlayerControlled') is False:
                        text = pick('함선이 궤도로 이륙했습니다', 'Ship dismissed to orbit')
                    else:
                        text = pick('지표면 이륙 완료', 'Liftoff from surface')
                    messages.append(self.engine.make_message(text, FOCUS, 'ship:liftoff', scope='journal_event'))
        elif event == 'MissionAccepted' and verbosity != 'quiet':
            name = data.get('LocalisedName') or data.get('Name')
            label = (
                name.strip()
                if isinstance(name, str) and name.strip() and not name.startswith('$')
                else pick('미션', 'Mission')
            )
            messages.append(self.engine.make_message(
                t('{label} 수락 완료', 'Accepted {label}', label=label),
                FOCUS, 'ship:mission_accepted', scope='journal_event',
            ))
        elif event in ('MissionCompleted', 'MissionFailed'):
            # Announced once by AccessibilityEngine._consume_journal.
            pass
        elif event == 'MarketBuy' and verbosity != 'quiet':
            item = data.get('Type_Localised') or data.get('Type')
            cnt = data.get('Count')
            if isinstance(item, str) and item.strip():
                if type(cnt) is int and cnt > 0:
                    text = t(
                        '{item} {tons} 구매 완료',
                        'Bought {tons} of {item}',
                        item=item.strip(), tons=format_tons(cnt),
                    )
                else:
                    text = t('{item} 구매 완료', 'Bought {item}', item=item.strip())
                messages.append(self.engine.make_message(text, FOCUS, 'ship:market_buy', scope='journal_event'))
        elif event == 'MarketSell' and verbosity != 'quiet':
            item = data.get('Type_Localised') or data.get('Type')
            cnt = data.get('Count')
            if isinstance(item, str) and item.strip():
                if type(cnt) is int and cnt > 0:
                    text = t(
                        '{item} {tons} 판매 완료',
                        'Sold {tons} of {item}',
                        item=item.strip(), tons=format_tons(cnt),
                    )
                else:
                    text = t('{item} 판매 완료', 'Sold {item}', item=item.strip())
                messages.append(self.engine.make_message(text, FOCUS, 'ship:market_sell', scope='journal_event'))
        elif event == 'CollectCargo' and verbosity != 'quiet':
            item = data.get('Type_Localised') or data.get('Type')
            label = (
                item.strip()
                if isinstance(item, str) and item.strip() and not item.strip().startswith('$')
                else pick('화물', 'Cargo')
            )
            parts = [t('{label} 화물 수거 완료', 'Collected {label}', label=label)]
            if data.get('MissionID') is not None:
                parts.append(pick('미션 화물', 'mission cargo'))
            elif data.get('Stolen') is True:
                parts.append(pick('불법 화물', 'stolen cargo'))
            messages.append(self.engine.make_message(', '.join(parts), FOCUS, 'ship:collect_cargo', scope='journal_event'))
        elif event == 'MaterialCollected' and verbosity != 'quiet':
            item = data.get('Name_Localised') or data.get('Name')
            cnt = data.get('Count')
            if isinstance(item, str) and item.strip() and not item.strip().startswith('$'):
                if type(cnt) is int and cnt > 1:
                    text = t('{item} {cnt}개 소재 수집 완료', 'Collected {cnt} {item}', item=item.strip(), cnt=cnt)
                else:
                    text = t('{item} 소재 수집 완료', 'Collected {item}', item=item.strip())
                messages.append(self.engine.make_message(text, INFO, 'ship:collect_material', scope='journal_event'))
        elif event == 'FuelScoop':
            total = data.get('Total')
            cap = self._fuel_capacity
            if isinstance(total, (int, float)) and isinstance(cap, (int, float)) and cap > 0:
                ratio = float(total) / float(cap)
                if ratio >= 0.995:
                    if not self._fuel_full_announced and verbosity != 'quiet':
                        self._fuel_full_announced = True
                        messages.append(self.engine.make_message(
                            pick('연료 보충 완료, 항성에서 벗어나세요', 'Fuel tank full, move away from the star'),
                            FOCUS, 'ship:fuel_scoop_full', scope='journal_event',
                        ))
                elif ratio < 0.98:
                    self._fuel_full_announced = False
        elif event == 'CommitCrime':
            raw_ctype = str(data.get('CrimeType') or '').strip()
            crime_label = (
                self._CRIME_TYPE_LABELS.get(raw_ctype.lower())
                or _humanize_enum_token(raw_ctype)
                or pick('위반', 'Offence')
            )
            bounty = data.get('Bounty')
            fine = data.get('Fine')
            if isinstance(bounty, (int, float)) and bounty > 0:
                text = t(
                    '현상금 부과, {crime}, {amount}. 정거장 익명 접근 주의',
                    'Bounty incurred, {crime}, {amount}. Station anonymous access applies',
                    crime=crime_label, amount=format_credits(int(round(bounty))),
                )
            elif isinstance(fine, (int, float)) and fine > 0:
                text = t(
                    '벌금 부과, {crime}, {amount}. 교신처 치안국에서 납부 필요',
                    'Fine incurred, {crime}, {amount}. Pay at Administrative Contact',
                    crime=crime_label, amount=format_credits(int(round(fine))),
                )
            else:
                text = t('범죄 기록 발생, {crime}', 'Crime committed, {crime}', crime=crime_label)
            messages.append(self.engine.make_message(text, WARNING, 'ship:commit_crime', scope='journal_event'))
        elif event == 'PayFines' and verbosity != 'quiet':
            amt = data.get('Amount')
            broker = data.get('BrokerPercentage')
            brk_s = (
                t(' (중개 수수료 {pct}%)', ' (broker fee {pct}%)', pct=round(broker))
                if isinstance(broker, (int, float)) and broker > 0
                else ''
            )
            if isinstance(amt, (int, float)) and amt > 0:
                text = t(
                    '벌금 {amt} 납부 완료{brk}',
                    'Paid fine of {amt}{brk}',
                    amt=format_credits(int(round(amt))), brk=brk_s,
                )
            else:
                text = t('벌금 납부 완료{brk}', 'Fine paid{brk}', brk=brk_s)
            messages.append(self.engine.make_message(text, FOCUS, 'ship:pay_fines', scope='journal_event'))
        elif event == 'PayBounties' and verbosity != 'quiet':
            amt = data.get('Amount')
            broker = data.get('BrokerPercentage')
            brk_s = (
                t(' (중개 수수료 {pct}%)', ' (broker fee {pct}%)', pct=round(broker))
                if isinstance(broker, (int, float)) and broker > 0
                else ''
            )
            if isinstance(amt, (int, float)) and amt > 0:
                text = t(
                    '현상금 {amt} 정산 완료{brk}',
                    'Paid bounty of {amt}{brk}',
                    amt=format_credits(int(round(amt))), brk=brk_s,
                )
            else:
                text = t('현상금 정산 완료{brk}', 'Bounty paid{brk}', brk=brk_s)
            messages.append(self.engine.make_message(text, FOCUS, 'ship:pay_bounties', scope='journal_event'))
        elif event == 'RedeemVoucher' and verbosity != 'quiet':
            raw_vtype = str(data.get('Type') or '').strip()
            vlabel = (
                self._VOUCHER_TYPE_LABELS.get(raw_vtype.lower())
                or _humanize_enum_token(raw_vtype)
                or pick('바우처', 'voucher')
            )
            amt = data.get('Amount')
            if isinstance(amt, (int, float)) and amt > 0:
                text = t(
                    '{voucher} {amt} 수령 완료',
                    'Redeemed {voucher}, {amt}',
                    voucher=vlabel, amt=format_credits(int(round(amt))),
                )
            else:
                text = t('{voucher} 수령 완료', 'Redeemed {voucher}', voucher=vlabel)
            messages.append(self.engine.make_message(text, FOCUS, 'ship:redeem_voucher', scope='journal_event'))
        elif event == 'Synthesis' and verbosity != 'quiet':
            raw_name = str(data.get('Name') or '').strip()
            label = raw_name if raw_name and not raw_name.startswith('$') else pick('소모품', 'item')
            messages.append(self.engine.make_message(
                t('{name} 합성 완료', 'Synthesized {name}', name=label),
                FOCUS, 'ship:synthesis', scope='journal_event',
            ))
        elif event in ('SellExplorationData', 'MultiSellExplorationData') and verbosity != 'quiet':
            total = data.get('TotalEarnings')
            bonus = data.get('Bonus')
            if not isinstance(total, (int, float)):
                base = data.get('BaseValue')
                if isinstance(base, (int, float)):
                    total = float(base) + (float(bonus) if isinstance(bonus, (int, float)) else 0.0)
            total_s = (
                t(', 총 {amt}', ', total {amt}', amt=format_credits(int(round(total))))
                if isinstance(total, (int, float)) and total > 0
                else ''
            )
            bonus_s = (
                t(' (보너스 {amt} 포함)', ' (including {amt} bonus)', amt=format_credits(int(round(bonus))))
                if isinstance(bonus, (int, float)) and bonus > 0
                else ''
            )
            messages.append(self.engine.make_message(
                t('탐사 데이터 판매 완료{total}{bonus}', 'Sold exploration data{total}{bonus}', total=total_s, bonus=bonus_s),
                FOCUS, 'ship:sell_exploration', scope='journal_event',
            ))
        elif event in ('BuyDrones', 'SellDrones') and verbosity != 'quiet':
            cnt = data.get('Count')
            if event == 'BuyDrones':
                if type(cnt) is int and cnt > 0:
                    text = t('림펫 {cnt}개 구매 완료', 'Bought {limpets}', cnt=cnt, limpets=plural_en(cnt, 'limpet'))
                else:
                    text = pick('림펫 구매 완료', 'Bought limpets')
            else:
                if type(cnt) is int and cnt > 0:
                    text = t('림펫 {cnt}개 판매 완료', 'Sold {limpets}', cnt=cnt, limpets=plural_en(cnt, 'limpet'))
                else:
                    text = pick('림펫 판매 완료', 'Sold limpets')
            messages.append(self.engine.make_message(text, FOCUS, 'ship:drones', scope='journal_event'))
        elif event == 'ModuleBuy' and verbosity != 'quiet':
            mod = self._clean_item_name(data.get('BuyItem_Localised'), data.get('BuyItem'), pick('모듈', 'module'))
            price = data.get('BuyPrice')
            price_s = f', {format_credits(int(round(price)))}' if isinstance(price, (int, float)) and price > 0 else ''
            messages.append(self.engine.make_message(
                t('{mod} 구매 및 장착 완료{price}', 'Bought and fitted {mod}{price}', mod=mod, price=price_s),
                FOCUS, 'ship:module_buy', scope='journal_event',
            ))
        elif event == 'ModuleSell' and verbosity != 'quiet':
            mod = self._clean_item_name(data.get('SellItem_Localised'), data.get('SellItem'), pick('모듈', 'module'))
            price = data.get('SellPrice')
            price_s = f', {format_credits(int(round(price)))}' if isinstance(price, (int, float)) and price > 0 else ''
            messages.append(self.engine.make_message(
                t('{mod} 판매 완료{price}', 'Sold {mod}{price}', mod=mod, price=price_s),
                FOCUS, 'ship:module_sell', scope='journal_event',
            ))
        elif event == 'ModuleStore' and verbosity != 'quiet':
            mod = self._clean_item_name(data.get('StoredItem_Localised'), data.get('StoredItem'), pick('모듈', 'module'))
            messages.append(self.engine.make_message(
                t('{mod} 보관 완료', 'Stored {mod}', mod=mod),
                FOCUS, 'ship:module_store', scope='journal_event',
            ))
        elif event == 'ModuleRetrieve' and verbosity != 'quiet':
            mod = self._clean_item_name(data.get('RetrievedItem_Localised'), data.get('RetrievedItem'), pick('모듈', 'module'))
            messages.append(self.engine.make_message(
                t('{mod} 회수 및 장착 완료', 'Retrieved and fitted {mod}', mod=mod),
                FOCUS, 'ship:module_retrieve', scope='journal_event',
            ))
        elif event == 'ModuleSwap' and verbosity != 'quiet':
            mod = self._clean_item_name(data.get('FromItem_Localised'), data.get('FromItem'), pick('모듈', 'module'))
            messages.append(self.engine.make_message(
                t('{mod} 슬롯 교체 완료', 'Swapped {mod} slot', mod=mod),
                FOCUS, 'ship:module_swap', scope='journal_event',
            ))
        elif event == 'ShipyardBuy' and verbosity != 'quiet':
            ship = self._clean_item_name(data.get('ShipType_Localised'), data.get('ShipType'), pick('함선', 'ship'))
            price = data.get('ShipPrice')
            price_s = f', {format_credits(int(round(price)))}' if isinstance(price, (int, float)) and price > 0 else ''
            messages.append(self.engine.make_message(
                t('{ship} 함선 구매 완료{price}', 'Bought ship {ship}{price}', ship=ship, price=price_s),
                FOCUS, 'ship:shipyard_buy', scope='journal_event',
            ))
        elif event == 'ShipyardSwap' and verbosity != 'quiet':
            ship = self._clean_item_name(data.get('ShipType_Localised'), data.get('ShipType'), pick('함선', 'ship'))
            messages.append(self.engine.make_message(
                t('{ship} 함선으로 탑승 교체 완료', 'Switched ship to {ship}', ship=ship),
                FOCUS, 'ship:shipyard_swap', scope='journal_event',
            ))
        elif event == 'ShipyardTransfer' and verbosity != 'quiet':
            ship = self._clean_item_name(data.get('ShipType_Localised'), data.get('ShipType'), pick('함선', 'ship'))
            tsec = data.get('TransferTime')
            if isinstance(tsec, (int, float)) and tsec > 0:
                mins = max(1, round(float(tsec) / 60.0))
                time_s = t(', 약 {mins}분 소요', ', about {dur}', mins=mins, dur=plural_en(mins, 'minute'))
            else:
                time_s = ''
            messages.append(self.engine.make_message(
                t('{ship} 이송 요청 완료{time}', 'Requested transfer of {ship}{time}', ship=ship, time=time_s),
                FOCUS, 'ship:shipyard_transfer', scope='journal_event',
            ))
        elif event == 'MissionAbandoned' and verbosity != 'quiet':
            name = self._clean_item_name(data.get('LocalisedName'), data.get('Name'), pick('미션', 'Mission'))
            messages.append(self.engine.make_message(
                t('{name} 포기 완료', 'Abandoned {name}', name=name),
                FOCUS, 'ship:mission_abandoned', scope='journal_event',
            ))
        elif event == 'CargoDepot' and verbosity != 'quiet':
            utype = str(data.get('UpdateType') or '').strip()
            total_it = data.get('TotalItemsToDeliver')
            done_it = data.get('ItemsCollected') if utype == 'Collect' else data.get('ItemsDelivered')
            if type(done_it) is int and type(total_it) is int and total_it > 0:
                rem = max(0, total_it - done_it)
                if utype == 'Collect':
                    if rem == 0:
                        text = t(
                            '화물 적재 {done}/{total}톤, 완료',
                            'Cargo collected {done} of {total} tons, complete',
                            done=done_it, total=total_it,
                        )
                    else:
                        text = t(
                            '화물 적재 {done}/{total}톤, 남은 {rem}톤',
                            'Cargo collected {done} of {total} tons, {rem_tons} remaining',
                            done=done_it, total=total_it, rem=rem, rem_tons=format_tons(rem),
                        )
                else:
                    if rem == 0:
                        text = t(
                            '미션 화물 배달 {done}/{total}톤, 완료',
                            'Mission cargo delivered {done} of {total} tons, complete',
                            done=done_it, total=total_it,
                        )
                    else:
                        text = t(
                            '미션 화물 배달 {done}/{total}톤, 남은 {rem}톤',
                            'Mission cargo delivered {done} of {total} tons, {rem_tons} remaining',
                            done=done_it, total=total_it, rem=rem, rem_tons=format_tons(rem),
                        )
                messages.append(self.engine.make_message(text, FOCUS, 'ship:cargo_depot', scope='journal_event'))
        elif event == 'ReceiveText':
            raw_msg = data.get('Message')
            if isinstance(raw_msg, str):
                for prefixes, prio, key, allow_in_quiet in self._RECEIVE_TEXT_RULES:
                    if raw_msg.startswith(prefixes):
                        if allow_in_quiet or verbosity != 'quiet':
                            text = self._format_receive_text(data, raw_msg, allow_token_fallback=True)
                            if text:
                                messages.append(self.engine.make_message(text, prio, key, scope='journal_event'))
                        return messages
                if (verbosity != 'quiet'
                        and data.get('Channel') == 'npc'
                        and not (data.get('From_Localised') or data.get('From'))
                        and not raw_msg.startswith(self._RECEIVE_TEXT_SUPPRESS_PREFIXES)):
                    text = self._format_receive_text(data, raw_msg, allow_token_fallback=False)
                    if text:
                        messages.append(self.engine.make_message(text, INFO, 'ship:system_notice', scope='journal_event'))
                        return messages
            if verbosity == 'verbose':
                text = self._format_receive_text(data, raw_msg if isinstance(raw_msg, str) else None, allow_token_fallback=False)
                if text:
                    messages.append(self.engine.make_message(
                        t('통신, {text}', 'Comms, {text}', text=text),
                        INFO, 'ship:comms', scope='journal_event',
                    ))
        return messages
