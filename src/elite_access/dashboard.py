"""Second-phase '/' modal dashboard: read-only ship/status panel + explicit ship system controls.

Browsing (Up/Down/Left/Right and semantic single-letter quick-read keys) is
strictly read-only and never modifies game state or sends input. Explicit
activation (Enter/Space) on a controllable ship system item returns a typed
ShipActionRequest backed by the user's verified active keyboard bindings.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Any, Mapping

from .accessibility import AccessibilityEngine, FOCUS, GUI_FOCUS, INFO
from .dashboard_help import dashboard_help_text
from .dashboard_safety_items import (
    build_celestial_safety_dashboard_items,
    handle_celestial_safety_dashboard_action,
)
from .dashboard_universe import build_universe_category_for_dashboard, format_universe_quick_read
from .docking_reasons import docking_denied_reason
from .i18n import format_credits, format_tons, is_korean, pick, plural_en, position_text, t
from .protocol import SpeechMessage
from .state_catalog import (
    StateEntry,
    state_entry_is_valid,
    state_entry_primary_invalidated,
    state_entry_value,
)


_MODULE_SIZE_CLASS_RE = re.compile(r'size(\d+)_class(\d+)')
_MODULE_SKIP_SLOT_PREFIXES = (
    'PaintJob', 'Decal', 'ShipName', 'ShipID',
    'VesselVoice', 'WeaponColour', 'EngineColour', 'Bobble',
)
_PANEL_FOCUS_ACTIONS = frozenset({
    'FocusLeftPanel', 'FocusRightPanel', 'FocusCommsPanel', 'FocusRadarPanel',
    'FocusLeftPanel_Buggy', 'FocusRightPanel_Buggy', 'FocusCommsPanel_Buggy', 'FocusRadarPanel_Buggy',
})
_HUD_FORMATTERS: tuple[Any, Any] | None = None


def _get_hud_formatters():
    global _HUD_FORMATTERS
    if _HUD_FORMATTERS is None:
        from native.hubs.scaleform import format_speed_value, format_throttle_value
        _HUD_FORMATTERS = (format_speed_value, format_throttle_value)
    return _HUD_FORMATTERS


SCOOPABLE_STAR_CLASSES = frozenset({'K', 'G', 'B', 'F', 'O', 'A', 'M'})

VK_UP = 0x26
VK_DOWN = 0x28
VK_LEFT = 0x25
VK_RIGHT = 0x27
VK_RETURN = 0x0D
VK_SPACE = 0x20
VK_ESCAPE = 0x1B
VK_OEM_2 = 0xBF  # '/' key on US/KR keyboards

_KEY_FRIENDLY_NAME_PAIRS: dict[str, tuple[str, str]] = {
    'Key_UpArrow': ('위쪽 화살표', 'Up Arrow'),
    'Key_DownArrow': ('아래쪽 화살표', 'Down Arrow'),
    'Key_LeftArrow': ('왼쪽 화살표', 'Left Arrow'),
    'Key_RightArrow': ('오른쪽 화살표', 'Right Arrow'),
    'Key_Space': ('스페이스', 'Space'),
    'Key_Enter': ('엔터', 'Enter'),
    'Key_Escape': ('ESC', 'Escape'),
    'Key_Backspace': ('백스페이스', 'Backspace'),
    'Key_Tab': ('탭', 'Tab'),
    'Key_Home': ('Home', 'Home'),
    'Key_End': ('End', 'End'),
    'Key_Insert': ('Insert', 'Insert'),
    'Key_Delete': ('Delete', 'Delete'),
    'Key_LeftControl': ('왼쪽 Ctrl', 'Left Ctrl'),
    'Key_RightControl': ('오른쪽 Ctrl', 'Right Ctrl'),
    'Key_LeftAlt': ('왼쪽 Alt', 'Left Alt'),
    'Key_RightAlt': ('오른쪽 Alt', 'Right Alt'),
    'Key_LeftShift': ('왼쪽 Shift', 'Left Shift'),
    'Key_RightShift': ('오른쪽 Shift', 'Right Shift'),
    'Key_Slash': ('/', '/'),
    'Key_SemiColon': (';', ';'),
    'Key_Comma': (',', ','),
    'Key_Period': ('.', '.'),
    'Key_F2': ('F2', 'F2'),
    'Key_F3': ('F3', 'F3'),
    'Key_F4': ('F4', 'F4'),
    'Key_F5': ('F5', 'F5'),
}


def _key_friendly_name(key: str) -> str:
    pair = _KEY_FRIENDLY_NAME_PAIRS.get(key)
    if pair is not None:
        return pick(pair[0], pair[1])
    return key.removeprefix('Key_')


def format_binding_entry(entry: Mapping[str, Any]) -> str:
    parts = [_key_friendly_name(m) for m in entry.get('modifiers', ())]
    key = entry.get('key', '')
    parts.append(_key_friendly_name(key))
    return '+'.join(parts)


def resolve_dashboard_toggle_binding(bindings: Mapping[str, Any] | None, vehicle_context: str | None) -> tuple[int, bool]:
    """Return (vk_code, require_alt) for toggling the dashboard without colliding with active game bindings.

    In ship/srv/menu contexts '/' is used directly unless the user bound bare
    Key_Slash in that context; when conflicted (e.g. on_foot HumanoidWalkButton)
    it falls back to Alt+/.
    """
    ctx = vehicle_context if vehicle_context in {'general', 'ship', 'srv', 'on_foot'} else 'ship'
    if not isinstance(bindings, Mapping) or not bindings.get('confirmed'):
        return (VK_OEM_2, ctx == 'on_foot')
    by_ctx = bindings.get('actions_by_context', {})
    actions = by_ctx.get(ctx, {}) if isinstance(by_ctx, Mapping) else {}
    slash_conflicts = False
    for action_name, entries in actions.items():
        # HumanoidWalkButton is on-foot only even when duplicated into general preset files.
        if ctx != 'on_foot' and action_name.startswith('Humanoid'):
            continue
        for entry in entries:
            if entry.get('key') == 'Key_Slash' and not entry.get('modifiers'):
                slash_conflicts = True
                break
        if slash_conflicts:
            break
    return (VK_OEM_2, slash_conflicts)


def _fmt_num(value: float) -> str:
    return f'{value:.2f}'.rstrip('0').rstrip('.')


def _format_scalar_unit(num_str: str, unit: str | None) -> str:
    if not unit:
        return num_str
    if is_korean():
        return f'{num_str}{unit}'
    if unit == '%':
        return f'{num_str}%'
    if num_str == '1' and unit in {'tons', 'jumps', 'degrees', 'credits'}:
        return f'1 {unit[:-1]}'
    return f'{num_str} {unit}'


def _is_reverse_speed(raw_speed: Any, throttle_desired: Any) -> bool:
    if isinstance(raw_speed, str):
        s = raw_speed.strip()
        if s:
            try:
                num = float(s.replace(',', ''))
            except ValueError:
                num = None
            if num is not None:
                if num == 0.0:
                    return False
                if num < 0.0:
                    return True
    return isinstance(throttle_desired, (int, float)) and throttle_desired <= -0.05


@dataclass(frozen=True)
class ShipActionRequest:
    """Explicit user-requested ship control action, backed by verified active bindings."""
    action_name: str
    context: str
    label: str
    key: str
    modifiers: tuple[str, ...]
    display_key: str


@dataclass(frozen=True)
class DashboardItem:
    id: str
    label: str
    value_text: str
    action_name: str | None = None
    action_context: str = 'ship'
    detail_text: str | None = None


@dataclass(frozen=True)
class DashboardResult:
    messages: tuple[SpeechMessage, ...]
    action: ShipActionRequest | None = None
    opened: bool | None = None


_DOCKING_STATUS_PAIRS: dict[str, tuple[str, str]] = {
    'requested': ('도킹 요청됨', 'Docking requested'),
    'granted': ('도킹 허가됨', 'Docking granted'),
    'denied': ('도킹 거부됨', 'Docking denied'),
    'cancelled': ('도킹 취소됨', 'Docking cancelled'),
    'timeout': ('도킹 시간 초과', 'Docking timed out'),
    'docked': ('도킹됨', 'Docked'),
    'undocked': ('도킹 해제됨', 'Undocked'),
}

_VEHICLE_PAIRS: dict[str, tuple[str, str]] = {
    'ship': ('본선 탑승', 'In ship'),
    'fighter': ('파이터 탑승', 'In fighter'),
    'srv': ('SRV 탑승', 'In SRV'),
    'on_foot': ('도보 상태', 'On foot'),
}

_LEGAL_STATE_LABELS: dict[str, str] = {
    'Clean': 'Clean',
    'Speeding': 'Speeding',
    'IllegalCargo': 'Illegal Cargo',
    'Wanted': 'Wanted',
    'Hostile': 'Hostile',
    'PassengerWanted': 'Passenger Wanted',
    'Warrant': 'Warrant',
    'Allied': 'Allied',
}
_WARNING_LEGAL_STATES = frozenset({'Wanted', 'Hostile', 'IllegalCargo', 'PassengerWanted', 'Warrant'})

_CONTROLLABLE_SPECS: tuple[
    tuple[str, str, str, str | None, str, tuple[tuple[str, str], tuple[str, str]] | None],
    ...,
] = (
    ('ctrl.landing_gear', '착륙 장치', 'Landing gear', 'controls.landing_gear', 'LandingGearToggle', (('전개', '수납'), ('deployed', 'retracted'))),
    ('ctrl.hardpoints', '하드포인트', 'Hardpoints', 'controls.hardpoints', 'DeployHardpointToggle', (('전개', '수납'), ('deployed', 'retracted'))),
    ('ctrl.cargo_scoop', '화물 스쿠프', 'Cargo scoop', 'controls.cargo_scoop', 'ToggleCargoScoop', (('전개', '수납'), ('deployed', 'retracted'))),
    ('ctrl.flight_assist', '비행 보조', 'Flight assist', 'controls.flight_assist', 'ToggleFlightAssist', (('켜짐', '꺼짐'), ('on', 'off'))),
    ('ctrl.hud_mode', 'HUD 모드', 'HUD mode', 'controls.hud_analysis_mode', 'PlayerHUDModeToggle', (('분석 모드', '전투 모드'), ('Analysis mode', 'Combat mode'))),
    ('ctrl.lights', '함선 라이트', 'Ship lights', 'controls.lights', 'ShipSpotLightToggle', (('켜짐', '꺼짐'), ('on', 'off'))),
    ('ctrl.night_vision', '야간 투시', 'Night vision', 'controls.night_vision', 'NightVisionToggle', (('켜짐', '꺼짐'), ('on', 'off'))),
    ('ctrl.silent_running', '사일런트 러닝', 'Silent running', 'controls.silent_running', 'ToggleButtonUpInput', (('켜짐', '꺼짐'), ('on', 'off'))),
    ('ctrl.fire_group', '사격 그룹 전환', 'Cycle fire group', 'controls.fire_group', 'CycleFireGroupNext', None),
    ('ctrl.pips_sys', '전력 배분: 시스템 증가', 'Power distribution: increase Systems', 'controls.pips', 'IncreaseSystemsPower', None),
    ('ctrl.pips_eng', '전력 배분: 엔진 증가', 'Power distribution: increase Engines', 'controls.pips', 'IncreaseEnginesPower', None),
    ('ctrl.pips_wep', '전력 배분: 무기 증가', 'Power distribution: increase Weapons', 'controls.pips', 'IncreaseWeaponsPower', None),
    ('ctrl.pips_reset', '전력 배분: 균형 초기화', 'Power distribution: reset balanced', 'controls.pips', 'ResetPowerDistribution', None),
    ('ctrl.fsd', 'FSD / 슈퍼크루즈 전환', 'Toggle FSD / Supercruise', 'flight.supercruise', 'HyperSuperCombination', (('슈퍼크루즈 중', '일반 공간'), ('in supercruise', 'normal space'))),
    ('ctrl.stop_speed', '함선 정지 (속도 0%)', 'Stop ship (0% throttle)', None, 'SetSpeedZero', None),
    ('ctrl.target_ahead', '전방 표적 선택', 'Select target ahead', 'target.ship', 'SelectTarget', None),
    ('ctrl.target_next', '다음 표적 순환', 'Cycle next target', 'target.ship', 'CycleNextTarget', None),
    ('ctrl.subsystem_next', '다음 서브시스템 순환', 'Cycle next subsystem', 'target.subsystem', 'CycleNextSubsystem', None),
    ('ctrl.panel_left', '좌측 외부 패널 열기', 'Open left external panel', 'navigation.gui_focus', 'FocusLeftPanel', None),
    ('ctrl.panel_right', '우측 내부 패널 열기', 'Open right internal panel', 'navigation.gui_focus', 'FocusRightPanel', None),
    ('ctrl.panel_comms', '통신 패널 열기', 'Open comms panel', 'navigation.gui_focus', 'FocusCommsPanel', None),
    ('ctrl.panel_role', '역할 패널 열기', 'Open role panel', 'navigation.gui_focus', 'FocusRadarPanel', None),
)

_SRV_CONTROLLABLE_SPECS: tuple[
    tuple[str, str, str, str | None, str, tuple[tuple[str, str], tuple[str, str]] | None],
    ...,
] = (
    ('ctrl.srv_handbrake', 'SRV 수동 브레이크', 'SRV handbrake', 'controls.srv_handbrake', 'AutoBreakBuggyButton', (('켜짐', '꺼짐'), ('on', 'off'))),
    ('ctrl.srv_drive_assist', 'SRV 주행 보조', 'SRV drive assist', 'controls.srv_drive_assist', 'ToggleDriveAssist', (('켜짐', '꺼짐'), ('on', 'off'))),
    ('ctrl.srv_cargo_scoop', '화물 스쿠프', 'Cargo scoop', 'controls.cargo_scoop', 'ToggleCargoScoop_Buggy', (('전개', '수납'), ('deployed', 'retracted'))),
    ('ctrl.srv_turret', 'SRV 포탑 모드', 'SRV turret mode', 'controls.srv_turret', 'ToggleBuggyTurretButton', (('켜짐', '꺼짐'), ('on', 'off'))),
    ('ctrl.srv_headlights', 'SRV 상향등', 'SRV high beam', 'controls.srv_high_beam', 'HeadlightsBuggyButton', (('켜짐', '꺼짐'), ('on', 'off'))),
    ('ctrl.srv_recall_ship', '함선 호출 / 귀환', 'Recall / dismiss ship', None, 'RecallDismissShip', None),
    ('ctrl.srv_hud_mode', 'HUD 모드', 'HUD mode', 'controls.hud_analysis_mode', 'PlayerHUDModeToggle_Buggy', (('분석 모드', '전투 모드'), ('Analysis mode', 'Combat mode'))),
    ('ctrl.night_vision', '야간 투시', 'Night vision', 'controls.night_vision', 'NightVisionToggle', (('켜짐', '꺼짐'), ('on', 'off'))),
    ('ctrl.srv_fire_group', '사격 그룹 전환', 'Cycle fire group', 'controls.fire_group', 'BuggyCycleFireGroupNext', None),
    ('ctrl.srv_pips_sys', '전력 배분: 시스템 증가', 'Power distribution: increase Systems', 'controls.pips', 'IncreaseSystemsPower_Buggy', None),
    ('ctrl.srv_pips_eng', '전력 배분: 엔진 증가', 'Power distribution: increase Engines', 'controls.pips', 'IncreaseEnginesPower_Buggy', None),
    ('ctrl.srv_pips_wep', '전력 배분: 무기 증가', 'Power distribution: increase Weapons', 'controls.pips', 'IncreaseWeaponsPower_Buggy', None),
    ('ctrl.srv_pips_reset', '전력 배분: 균형 초기화', 'Power distribution: reset balanced', 'controls.pips', 'ResetPowerDistribution_Buggy', None),
    ('ctrl.srv_target_ahead', '전방 표적 선택', 'Select target ahead', 'target.ship', 'SelectTarget_Buggy', None),
    ('ctrl.srv_panel_left', '좌측 외부 패널 열기', 'Open left external panel', 'navigation.gui_focus', 'FocusLeftPanel_Buggy', None),
    ('ctrl.srv_panel_right', '우측 내부 패널 열기', 'Open right internal panel', 'navigation.gui_focus', 'FocusRightPanel_Buggy', None),
    ('ctrl.srv_panel_comms', '통신 패널 열기', 'Open comms panel', 'navigation.gui_focus', 'FocusCommsPanel_Buggy', None),
    ('ctrl.srv_panel_role', '역할 패널 열기', 'Open role panel', 'navigation.gui_focus', 'FocusRadarPanel_Buggy', None),
)

QUICK_KEY_MAP = {
    'f': 'fuel',
    's': 'shields',
    'h': 'hull_heat',
    'p': 'pips',
    'g': 'systems',
    't': 'target',
    'n': 'navigation',
    'l': 'location',
    'c': 'cargo',
    'm': 'missions',
    'w': 'warnings',
    'r': 'comms',
    'a': 'position',
    'u': 'universe',
    'i': 'help',
    'k': 'help',
}


def __getattr__(name: str) -> Any:
    if name == 'DASHBOARD_HELP_TEXT':
        return dashboard_help_text()
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


_MODULE_CLASS_RATING = {'1': 'E', '2': 'D', '3': 'C', '4': 'B', '5': 'A'}
_MODULE_SKIP_PREFIXES = (
    'paintjob_', 'decal', 'shipname', 'shipid',
    'weaponcolour', 'enginecolour', 'voicepack', 'bobble_',
)
_MODULE_SKIP_SLOTS = frozenset({
    'ShipCockpit', 'CargoHatch', 'PlanetaryApproachSuite', 'DataLinkScanner',
    'CodexScanner', 'DiscoveryScanner', 'ColonisationSuite', 'Armour',
})
_MODULE_PATTERNS: tuple[tuple[str, str], ...] = (
    ('int_hyperdrive_overcharge_', 'Frame Shift Drive (SCO)'),
    ('int_hyperdrive_', 'Frame Shift Drive'),
    ('int_engine_', 'Thrusters'),
    ('int_powerplant_', 'Power Plant'),
    ('int_powerdistributor_', 'Power Distributor'),
    ('int_lifesupport_', 'Life Support'),
    ('int_sensors_', 'Sensors'),
    ('int_fueltank_', 'Fuel Tank'),
    ('int_shieldgenerator_', 'Shield Generator'),
    ('int_cargorack_', 'Cargo Rack'),
    ('int_dockingcomputer_advanced', 'Advanced Docking Computer'),
    ('int_dockingcomputer_standard', 'Standard Docking Computer'),
    ('int_supercruiseassist', 'Supercruise Assist'),
    ('int_planetapproachsuite_', 'Planetary Approach Suite'),
    ('int_fuelscoop_', 'Fuel Scoop'),
    ('int_repairer_', 'Auto Field-Maintenance Unit'),
    ('int_hullreinforcement_', 'Hull Reinforcement Package'),
    ('int_modulereinforcement_', 'Module Reinforcement Package'),
    ('int_shieldcellbank_', 'Shield Cell Bank'),
    ('int_refinery_', 'Refinery'),
    ('int_detailedsurfacescanner_', 'Detailed Surface Scanner'),
    ('int_dronecontrol_prospector_', 'Prospector Limpet Controller'),
    ('int_collectorlimpetcontroller_', 'Collector Limpet Controller'),
    ('int_dronecontrol_collection_', 'Collector Limpet Controller'),
    ('int_dronecontrol_repair_', 'Repair Limpet Controller'),
    ('int_dronecontrol_fueltransfer_', 'Fuel Transfer Limpet Controller'),
    ('int_buggybay_', 'Planetary Vehicle Hangar'),
    ('int_fighterbay_', 'Fighter Hangar'),
    ('modularcargobaydoor', 'Cargo Hatch'),
    ('hpt_pulselaser_', 'Pulse Laser'),
    ('hpt_burstlaser_', 'Burst Laser'),
    ('hpt_beamlaser_', 'Beam Laser'),
    ('hpt_multicannon_', 'Multi-cannon'),
    ('hpt_cannon_', 'Cannon'),
    ('hpt_slugshot_', 'Fragment Cannon'),
    ('hpt_railgun_', 'Railgun'),
    ('hpt_plasmaaccelerator_', 'Plasma Accelerator'),
    ('hpt_dumbfiremissilerack_', 'Missile Rack'),
    ('hpt_basicmissilerack_', 'Missile Rack'),
    ('hpt_drunkmissilerack_', 'Missile Rack'),
    ('hpt_advancedtorppylon_', 'Torpedo Pylon'),
    ('hpt_minelauncher_', 'Mine Launcher'),
    ('hpt_mininglaser_', 'Mining Laser'),
    ('hpt_shieldbooster_', 'Shield Booster'),
    ('hpt_heatsinklauncher_', 'Heat Sink Launcher'),
    ('hpt_chafflauncher_', 'Chaff Launcher'),
    ('hpt_plasmapointdefence_', 'Point Defence'),
    ('hpt_pointdefence_', 'Point Defence'),
)
_SLOT_FALLBACK_LABELS: dict[str, str] = {
    'MainEngines': 'Thrusters',
    'FrameShiftDrive': 'Frame Shift Drive',
    'PowerPlant': 'Power Plant',
    'PowerDistributor': 'Power Distributor',
    'LifeSupport': 'Life Support',
    'Radar': 'Sensors',
    'CargoHatch': 'Cargo Hatch',
    'ShipCockpit': 'Canopy',
    'Armour': 'Armour',
    'FuelTank': 'Fuel Tank',
    'PlanetaryApproachSuite': 'Planetary Approach Suite',
}
_MODULE_DAMAGE_THRESHOLD = 0.85


def _format_module_name(mod: Mapping[str, Any]) -> str:
    raw_item = str(mod.get('Item') or '').strip()
    item = raw_item.lower()
    raw_slot = str(mod.get('Slot') or '').strip()
    base = None
    for prefix, label in _MODULE_PATTERNS:
        if item.startswith(prefix):
            base = label
            break
    if base is None:
        if 'cockpit' in item:
            base = 'Canopy'
        elif 'armour' in item:
            base = 'Armour'
        elif raw_slot and raw_slot in _SLOT_FALLBACK_LABELS:
            base = _SLOT_FALLBACK_LABELS[raw_slot]
        elif raw_slot and 'hardpoint' in raw_slot.lower():
            base = 'Hardpoint'
        elif raw_slot:
            base = raw_slot
        else:
            base = raw_item or pick('모듈', 'Module')
    match = _MODULE_SIZE_CLASS_RE.search(item)
    if match:
        rating = _MODULE_CLASS_RATING.get(match.group(2), match.group(2))
        return f'{base} {match.group(1)}{rating}'
    return base


def format_module_label(
    mod_or_slot: Mapping[str, Any] | str,
    slot_map: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    """Resolve a module dict or slot ID (e.g. 'Slot06_Size1') into an official English module name."""
    if isinstance(mod_or_slot, Mapping):
        return _format_module_name(mod_or_slot)
    slot = str(mod_or_slot or '').strip()
    if slot and slot_map and slot in slot_map:
        return _format_module_name(slot_map[slot])
    if slot in _SLOT_FALLBACK_LABELS:
        return _SLOT_FALLBACK_LABELS[slot]
    if 'hardpoint' in slot.lower():
        return 'Hardpoint'
    return slot or pick('모듈', 'Module')


def find_module_issues(
    mods: list[dict[str, Any]],
    *,
    damage_threshold: float = _MODULE_DAMAGE_THRESHOLD,
) -> tuple[list[str], list[str], list[str]]:
    """Inspect Loadout module list and return ``(disabled_0pct, damaged, powered_off)`` labels."""
    disabled: list[str] = []
    damaged_pairs: list[tuple[float, str]] = []
    powered_off: list[str] = []
    for m in mods:
        if not isinstance(m, Mapping):
            continue
        item = str(m.get('Item') or '').strip().lower()
        slot = str(m.get('Slot') or '').strip()
        if item.startswith(_MODULE_SKIP_PREFIXES) or slot.startswith(_MODULE_SKIP_SLOT_PREFIXES):
            continue
        name = _format_module_name(m)
        health = m.get('Health')
        if isinstance(health, (int, float)):
            if health <= 0.0:
                disabled.append(t('{name} 0% 비활성', '{name} 0% disabled', name=name))
                continue
            if health < damage_threshold:
                damaged_pairs.append((float(health), f'{name} {round(health * 100)}%'))
        if m.get('On') is False and slot not in _MODULE_SKIP_SLOTS:
            powered_off.append(t('{name} 꺼짐', '{name} offline', name=name))
    damaged_pairs.sort(key=lambda pair: pair[0])
    damaged = [label for _, label in damaged_pairs]
    return disabled, damaged, powered_off


_MISSION_CAMEL_BOUNDARY_RE = re.compile(r'(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])')


def _humanize_mission_key(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return ''
    low = cleaned.casefold()
    if cleaned.startswith('$') or cleaned.endswith(';') or low.startswith('mission_') or low.endswith('_name') or '_' in cleaned:
        cleaned = cleaned.strip('$').rstrip(';').strip()
        if cleaned.casefold().startswith('mission_'):
            cleaned = cleaned[len('mission_'):]
        if cleaned.casefold().endswith('_name'):
            cleaned = cleaned[:-len('_name')]
        parts: list[str] = []
        for part in cleaned.split('_'):
            part = part.strip()
            if not part:
                continue
            parts.append(_MISSION_CAMEL_BOUNDARY_RE.sub(' ', part))
        return ' '.join(parts).strip()
    return cleaned


def _format_mission_name(mission: Mapping[str, Any]) -> str:
    for key in ('LocalisedName', 'Name_Localised'):
        val = mission.get(key)
        if isinstance(val, str):
            stripped = val.strip()
            if stripped and not stripped.startswith('$'):
                return stripped
    raw_name = mission.get('Name')
    if isinstance(raw_name, str):
        humanized = _humanize_mission_key(raw_name)
        if humanized:
            return humanized
    return t('임무 {mid}', 'Mission {mid}', mid=mission.get('MissionID'))


def _parse_mission_expiry(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _format_mission_detail(mission: Mapping[str, Any], now: datetime | None) -> str:
    """One mission with its verified destination and remaining time (only fields that exist)."""
    parts = [_format_mission_name(mission)]
    system = mission.get('NewDestinationSystem') or mission.get('DestinationSystem')
    station = mission.get('NewDestinationStation') or mission.get('DestinationStation')
    dest = [v.strip() for v in (system, station) if isinstance(v, str) and v.strip() and not v.strip().startswith('$')]
    if dest:
        parts.append(t('목적지 {dest}', 'destination {dest}', dest=', '.join(dest)))
    expiry = _parse_mission_expiry(mission.get('Expiry'))
    if expiry is not None and now is not None:
        remaining = (expiry - now).total_seconds()
        if remaining <= 0:
            parts.append(pick('기한 만료', 'expired'))
        else:
            mins = max(1, int(remaining // 60))
            hours, mins_rem = divmod(mins, 60)
            if hours:
                parts.append(t('남은 시간 {h}시간 {m}분', '{h} h {m} min left', h=hours, m=mins_rem))
            else:
                parts.append(t('남은 시간 {m}분', '{m} min left', m=mins))
    return ', '.join(parts)


def _summarize_installed_modules(
    loadout_mods: list[dict[str, Any]],
    snap_mods: list[dict[str, Any]],
) -> tuple[str, str | None]:
    mods = loadout_mods or snap_mods
    if not mods:
        return pick('확인 불가', 'Unavailable'), None
    functional = [
        m for m in mods
        if not str(m.get('Item') or '').strip().lower().startswith(_MODULE_SKIP_PREFIXES)
        and not str(m.get('Slot') or '').startswith(_MODULE_SKIP_SLOT_PREFIXES)
    ]
    if not functional:
        functional = mods
    disabled, damaged, _powered_off = find_module_issues(functional) if loadout_mods else ([], [], [])
    issue_bits: list[str] = []
    if disabled:
        issue_bits.append(t(
            '비활성 {n}개({items})',
            '{n} disabled ({items})',
            n=len(disabled),
            items=', '.join(disabled[:3]),
        ))
    if damaged:
        issue_bits.append(t(
            '손상 {n}개({items})',
            '{n} damaged ({items})',
            n=len(damaged),
            items=', '.join(damaged[:3]),
        ))
    issue_suffix = f', {", ".join(issue_bits)}' if issue_bits else ''

    has_on = any('On' in m for m in functional)
    if has_on:
        powered = sum(1 for m in functional if m.get('On') is True)
        summary = t(
            '모듈 {total}개 중 {powered}개 켜짐{issues} (Enter로 상세 목록)',
            '{powered} of {total} modules powered{issues} (Enter for details)',
            total=len(functional),
            powered=powered,
            issues=issue_suffix,
        )
    else:
        drawing = sum(1 for m in functional if isinstance(m.get('Power'), (int, float)) and m['Power'] > 0)
        summary = t(
            '모듈 {total}개 (전력 사용 {drawing}개{issues}, Enter로 상세 목록)',
            '{total_en} ({drawing} powered{issues}, Enter for details)',
            total=len(functional),
            total_en=plural_en(len(functional), 'module'),
            drawing=drawing,
            issues=issue_suffix,
        )

    # Always include damaged/disabled modules (even CargoHatch/ShipCockpit) first in detail view.
    def _is_issue_mod(m: Mapping[str, Any]) -> bool:
        h = m.get('Health')
        return (isinstance(h, (int, float)) and h < _MODULE_DAMAGE_THRESHOLD) or m.get('On') is False

    issue_mods = [m for m in functional if _is_issue_mod(m)]
    normal_mods = [
        m for m in functional
        if not _is_issue_mod(m) and str(m.get('Slot') or '') not in _MODULE_SKIP_SLOTS
    ]
    key_mods = (issue_mods + normal_mods) or functional
    detail_parts: list[str] = []
    for m in key_mods[:14]:
        name = _format_module_name(m)
        health = m.get('Health')
        if isinstance(health, (int, float)) and health <= 0.0:
            detail_parts.append(t('{name} 0% 비활성', '{name} 0% disabled', name=name))
        elif isinstance(health, (int, float)) and health < _MODULE_DAMAGE_THRESHOLD:
            state_s = pick(' 꺼짐', ' offline') if m.get('On') is False else ''
            detail_parts.append(f'{name} {round(health * 100)}%{state_s}')
        elif 'On' in m:
            detail_parts.append(f"{name} {pick('켜짐', 'powered') if m.get('On') else pick('꺼짐', 'offline')}")
        elif isinstance(m.get('Power'), (int, float)) and m['Power'] > 0:
            detail_parts.append(f"{name} {_fmt_num(float(m['Power']))}MW")
        else:
            detail_parts.append(name)
    return summary, ', '.join(detail_parts) if detail_parts else None


class ShipDashboard:
    """Modal read-only status panel and explicit ship system control interface."""

    _CATEGORY_SPECS: tuple[tuple[str, str, str], ...] = (
        ('summary', '요약', 'Summary'),
        ('controls', '함선 제어', 'Ship Controls'),
        ('ship', '함선 상태', 'Ship Status'),
        ('navigation', '항법과 경로', 'Navigation and Route'),
        ('target', '표적과 위험', 'Target and Warnings'),
        ('cargo_missions', '화물과 임무', 'Cargo and Missions'),
        ('universe_mining', '우주와 채굴', 'Universe and Mining'),
    )

    @property
    def CATEGORIES(self) -> tuple[tuple[str, str], ...]:
        return tuple((cid, pick(ko, en)) for cid, ko, en in self._CATEGORY_SPECS)

    def __init__(
        self,
        engine: AccessibilityEngine,
        *,
        bindings: Mapping[str, Any] | None = None,
        post_jump_avoidance_getter=None,
        on_toggle_post_jump_avoidance=None,
        celestial_settings_getter=None,
        on_cycle_celestial_setting=None,
        runtime_module_faults_getter=None,
        ship_messages_getter=None,
        orbital_snapshot_getter=None,
        ui_root_snapshot_getter=None,
        ship_state_snapshot_getter=None,
        universe_snapshot_getter=None,
        data_flow_snapshot_getter=None,
        humanoid_snapshot_getter=None,
    ) -> None:
        self.engine = engine
        self._bindings = bindings
        self._post_jump_avoidance_getter = post_jump_avoidance_getter
        self._on_toggle_post_jump_avoidance = on_toggle_post_jump_avoidance
        self._celestial_settings_getter = celestial_settings_getter
        self._on_cycle_celestial_setting = on_cycle_celestial_setting
        self._runtime_module_faults_getter = runtime_module_faults_getter
        self._ship_messages_getter = ship_messages_getter
        self._orbital_snapshot_getter = orbital_snapshot_getter
        self._ui_root_snapshot_getter = ui_root_snapshot_getter
        self._ship_state_snapshot_getter = ship_state_snapshot_getter
        self._universe_snapshot_getter = universe_snapshot_getter
        self._data_flow_snapshot_getter = data_flow_snapshot_getter
        self._humanoid_snapshot_getter = humanoid_snapshot_getter
        self._hud_snapshot = None
        self._open = False
        self._cat_index = 0
        self._item_indices: dict[str, int] = {}
        self._seq = 0

    def _runtime_module_faults(self) -> tuple[str, ...]:
        if not callable(self._runtime_module_faults_getter):
            return ()
        try:
            faults = self._runtime_module_faults_getter()
            return tuple(str(f) for f in faults if isinstance(f, str) and f.strip())
        except Exception:
            return ()

    @staticmethod
    def _append_ship_computer_alerts(warnings: list[str], sc_view: Any, *, docked: bool = False) -> None:
        """Append distinct 1-hop CockpitInfoPanelController alerts to dashboard warnings."""
        if getattr(sc_view, 'life_support_active', False):
            rem = getattr(sc_view, 'best_life_support_time', None)
            lbl = (
                t('생명유지장치 비상 산소 {rem}', 'Emergency oxygen {rem}', rem=rem)
                if rem
                else pick('생명유지장치 경보', 'Life support alarm')
            )
            if lbl not in warnings:
                warnings.append(lbl)
        if getattr(sc_view, 'missile_alert', 0) > 0:
            lbl = pick('미사일 접근 경보', 'Incoming missile')
            if lbl not in warnings:
                warnings.append(lbl)
        if getattr(sc_view, 'torpedo_alert', 0) > 0:
            lbl = pick('어뢰 접근 경보', 'Incoming torpedo')
            if lbl not in warnings:
                warnings.append(lbl)
        if getattr(sc_view, 'limpet_alert', 0) > 0:
            lbl = pick('림펫 접근 경보', 'Incoming limpet')
            if lbl not in warnings:
                warnings.append(lbl)
        if not docked:
            prox = getattr(sc_view, 'proximity_alert', 0)
            if prox >= 2:
                lbl = pick('충돌 경고', 'Impact warning')
                if lbl not in warnings:
                    warnings.append(lbl)
            elif prox == 1:
                lbl = pick('근접 경고', 'Proximity warning')
                if lbl not in warnings:
                    warnings.append(lbl)
            if getattr(sc_view, 'navigation_alert', 0) > 0:
                lbl = pick('항법 감속 경보', 'Slow down alert')
                if lbl not in warnings:
                    warnings.append(lbl)
        if getattr(sc_view, 'leaving_scenario_alert', 0) > 0:
            lbl = pick('작전 구역 이탈 경고', 'Leaving scenario area')
            if lbl not in warnings:
                warnings.append(lbl)

    def _recent_ship_messages(self) -> tuple[str, ...]:
        if not callable(self._ship_messages_getter):
            return ()
        try:
            msgs = self._ship_messages_getter()
            return tuple(str(m) for m in msgs if isinstance(m, str) and m.strip())
        except Exception:
            return ()

    @staticmethod
    def _call_snapshot_getter(getter):
        if not callable(getter):
            return None
        try:
            return getter()
        except Exception:
            return None

    def _ui_root_snapshot(self):
        return self._call_snapshot_getter(self._ui_root_snapshot_getter)

    def _ship_state_snapshot(self):
        return self._call_snapshot_getter(self._ship_state_snapshot_getter)

    def _universe_snapshot(self):
        return self._call_snapshot_getter(self._universe_snapshot_getter)

    def _data_flow_snapshot(self):
        return self._call_snapshot_getter(self._data_flow_snapshot_getter)

    @property
    def is_open(self) -> bool:
        return self._open

    def set_bindings(self, bindings: Mapping[str, Any] | None) -> None:
        self._bindings = bindings

    def set_hud_snapshot(self, snapshot) -> None:
        self._hud_snapshot = snapshot

    def _msg(self, text: str, key: str, priority: int = FOCUS) -> SpeechMessage:
        self._seq += 1
        return self.engine.make_message(text, priority, f'dashboard:{key}:{self._seq}', scope='dashboard')

    def _by_id(self) -> dict[str, StateEntry]:
        return {entry.id: entry for entry in self.engine.list_states()}

    @staticmethod
    def _entry_available(entry: StateEntry | None) -> bool:
        return (
            entry is not None
            and entry.status in {'current', 'last_known'}
            and entry.value is not None
        )

    @staticmethod
    def _entry_current(entry: StateEntry | None) -> bool:
        return (
            entry is not None
            and entry.status == 'current'
            and entry.value is not None
        )

    @staticmethod
    def _entry_invalidated(entry: StateEntry) -> bool:
        return (
            entry.status == 'last_known'
            and (
                state_entry_primary_invalidated(entry)
                or (entry.reason not in (None, 'stale', 'expired'))
            )
        )

    @staticmethod
    def _entry_flag_true(entry: StateEntry | None) -> bool:
        return state_entry_is_valid(entry) and entry.value is True

    def _lookup_binding(self, action_name: str, context: str = 'ship') -> dict[str, Any] | None:
        if not isinstance(self._bindings, Mapping) or not self._bindings.get('confirmed'):
            return None
        by_ctx = self._bindings.get('actions_by_context', {})
        for ctx in (context, 'general'):
            actions = by_ctx.get(ctx, {}) if isinstance(by_ctx, Mapping) else {}
            entries = actions.get(action_name) if isinstance(actions, Mapping) else None
            if entries:
                return entries[0]
        return None

    def _format_legal_state(self, entry: StateEntry | None) -> str:
        if self._entry_available(entry) and isinstance(entry.value, str):
            raw = entry.value.strip()
            display = _LEGAL_STATE_LABELS.get(raw, raw)
            suffix = pick(' (이전 기록)', ' (stale)') if self._entry_invalidated(entry) else ''
            return display + suffix
        return self._status_text(entry)

    def _status_text(self, entry: StateEntry | None, *, bool_labels: tuple[str, str] | None = None) -> str:
        if entry is None or entry.status == 'unknown' or entry.value is None:
            if entry is not None and entry.status == 'conflict':
                return pick('출처 충돌로 확인 불가', 'Unavailable due to source conflict')
            if entry is not None and entry.status == 'not_applicable':
                return pick('해당 없음', 'Not applicable')
            return pick('확인 불가', 'Unavailable')
        suffix = pick(' (이전 기록)', ' (stale)') if self._entry_invalidated(entry) else ''
        val = entry.value
        if entry.id == 'context.vehicle':
            pair = _VEHICLE_PAIRS.get(val)
            return (pick(pair[0], pair[1]) if pair is not None else str(val)) + suffix
        if entry.id == 'navigation.gui_focus':
            return GUI_FOCUS.get(val, t('패널 {val}', 'Panel {val}', val=val)) + suffix
        if entry.id == 'controls.pips' and isinstance(val, tuple) and len(val) == 3:
            return t(
                '시스템 {s}, 엔진 {e}, 무기 {w}',
                'Systems {s}, Engines {e}, Weapons {w}',
                s=_fmt_num(val[0]),
                e=_fmt_num(val[1]),
                w=_fmt_num(val[2]),
            ) + suffix
        if entry.id == 'controls.fire_group' and type(val) is int:
            return t('{n}번 그룹', 'Fire group {n}', n=val + 1) + suffix
        if entry.id == 'docking.status':
            pair = _DOCKING_STATUS_PAIRS.get(val)
            return (pick(pair[0], pair[1]) if pair is not None else str(val)) + suffix
        if type(val) is bool:
            if bool_labels is not None:
                return (bool_labels[0] if val else bool_labels[1]) + suffix
            return (pick('켜짐', 'on') if val else pick('꺼짐', 'off')) + suffix
        if entry.id == 'commander.balance' and type(val) in (int, float):
            return format_credits(int(round(float(val)))) + suffix
        if type(val) in (int, float):
            return _format_scalar_unit(_fmt_num(float(val)), entry.unit) + suffix
        return f'{val}{suffix}'

    def _build_category_items(self, cat_id: str, *, by_id: dict[str, StateEntry] | None = None) -> list[DashboardItem]:
        if by_id is None:
            by_id = self._by_id()
        if cat_id == 'summary':
            warnings = [e.label for k, e in by_id.items() if k.startswith('warning.')
                        and e.status == 'current' and e.value is True]
            rt_faults = self._runtime_module_faults()
            if rt_faults:
                warnings.append(t(
                    '실시간 모듈 이상: {faults}',
                    'Live module faults: {faults}',
                    faults=', '.join(rt_faults[:3]),
                ))
            mod_disabled, mod_damaged, _ = find_module_issues(self.engine.loadout_modules())
            if mod_disabled:
                warnings.append(t(
                    '비활성 모듈: {mods}',
                    'Disabled modules: {mods}',
                    mods=', '.join(mod_disabled[:3]),
                ))
            if mod_damaged:
                warnings.append(t(
                    '손상 모듈: {mods}',
                    'Damaged modules: {mods}',
                    mods=', '.join(mod_damaged[:3]),
                ))
            ship_state = self._ship_state_snapshot()
            docked_warn = self._entry_flag_true(by_id.get('vehicle.docked'))
            if ship_state is not None:
                if getattr(ship_state, 'assist', None) is not None and ship_state.assist.is_being_scanned:
                    warnings.append(pick('함선 스캔 감지됨', 'Ship scan detected'))
                sc_view = getattr(ship_state, 'ship_computer', None)
                if sc_view is not None:
                    self._append_ship_computer_alerts(warnings, sc_view, docked=docked_warn)
            warn_text = ', '.join(warnings) if warnings else pick('활성 경고 없음', 'No active warnings')
            loc_parts = []
            for key in ('location.system', 'location.body', 'location.station'):
                e = by_id.get(key)
                if e and e.status in {'current', 'last_known'} and e.value:
                    loc_parts.append(f'{e.label} {e.value}')
            loc_text = ', '.join(loc_parts) if loc_parts else pick('확인 불가', 'Unavailable')
            sys_meta_data: dict[str, Any] = {}
            for state_k, payload_k in (
                ('location.star_class', 'StarClass'),
                ('location.system_security', 'SystemSecurity'),
                ('location.system_allegiance', 'SystemAllegiance'),
                ('location.system_economy', 'SystemEconomy'),
                ('location.system_population', 'Population'),
            ):
                ent = by_id.get(state_k)
                if ent and ent.status in {'current', 'last_known'} and ent.value is not None:
                    sys_meta_data[payload_k] = ent.value
            from .system_overview import format_system_overview
            sys_overview = format_system_overview(sys_meta_data)
            loc_detail = f'{loc_text}. {sys_overview}' if sys_overview else None
            def _flag_true(state_key: str) -> bool:
                return self._entry_flag_true(by_id.get(state_key))

            flight_bits = []
            for key, label_ko, label_en in (
                ('vehicle.docked', '도킹됨', 'Docked'),
                ('vehicle.landed', '착륙함', 'Landed'),
                ('flight.supercruise', '슈퍼크루즈', 'Supercruise'),
                ('flight.supercruise_overcharge', '과충전(SCO)', 'Supercruise Overcharge'),
                ('flight.supercruise_assist', '슈퍼크루즈 어시스트', 'Supercruise Assist'),
                ('flight.fsd_jump', 'FSD 도약 중', 'FSD jumping'),
                ('flight.mass_locked', '질량 잠금', 'Mass locked'),
                ('context.in_operation', '오퍼레이션 모드', 'In operation'),
            ):
                if _flag_true(key):
                    flight_bits.append(pick(label_ko, label_en))
            flight_text = ', '.join(flight_bits) if flight_bits else pick('일반 비행 또는 대기', 'Normal flight or idle')
            if self._hud_snapshot is not None:
                format_speed_value, format_throttle_value = _get_hud_formatters()
                raw_speed = getattr(self._hud_snapshot, 'speed_text', None)
                thr_desired = getattr(self._hud_snapshot, 'throttle_desired', None)
                spd = format_speed_value(raw_speed, throttle_desired=thr_desired)
                in_sc = _flag_true('flight.supercruise')
                thr = format_throttle_value(thr_desired, supercruise=in_sc)
                is_reverse = _is_reverse_speed(raw_speed, thr_desired)
                spd_label = (spd if is_reverse else t('속도 {spd}', 'Speed {spd}', spd=spd)) if spd else None
                hud_bits = [b for b in (spd_label, thr) if b]
                if hud_bits:
                    flight_text = f"{flight_text}, {', '.join(hud_bits)}"
            elif ship_state is not None:
                sc_c = getattr(ship_state, 'best_speed_c', None)
                spd_ms = getattr(ship_state, 'best_speed_m_s', None)
                if isinstance(sc_c, (int, float)) and sc_c >= 0.01:
                    c_str = f'{sc_c:.1f}c' if sc_c >= 1.0 else f'{sc_c:.2f}c'
                    flight_text = f"{flight_text}, {t('속도 {spd}', 'Speed {spd}', spd=c_str)}"
                elif isinstance(spd_ms, (int, float)) and spd_ms >= 1.0:
                    spd_val = int(round(spd_ms))
                    flight_text = f"{flight_text}, {t('속도 {spd}m/s', 'Speed {spd} m/s', spd=spd_val)}"
            ui_root = self._ui_root_snapshot()
            ship_parts = [by_id[k].value for k in ('ship.model', 'ship.name')
                          if k in by_id and by_id[k].status in {'current', 'last_known'} and by_id[k].value]
            if not ship_parts and ui_root is not None:
                ram_ship = getattr(ui_root, 'best_ship_model', '') or ''
                if ram_ship:
                    ship_parts = [ram_ship]
            ship_text = ' / '.join(ship_parts) if ship_parts else pick('확인 불가', 'Unavailable')
            if ui_root is not None and getattr(ui_root, 'role_panel', None) is not None:
                rp = ui_root.role_panel
                stat_bits = []
                if rp.hull_pct is not None and not self._entry_current(by_id.get('vehicle.hull')):
                    stat_bits.append(t('선체 {p}%', 'Hull {p}%', p=rp.hull_pct))
                if rp.shield_pct is not None and rp.shield_status >= 0:
                    stat_bits.append(t('보호막 {p}%', 'Shield {p}%', p=rp.shield_pct))
                if stat_bits and ship_parts:
                    ship_text = f"{ship_text}, {', '.join(stat_bits)}"
            crew_e = by_id.get('ship.npc_crew_active')
            if crew_e and crew_e.status == 'current' and crew_e.value is True:
                crew_lbl = pick('NPC 크루 탑승', 'NPC crew active')
                ship_text = f'{ship_text}, {crew_lbl}' if ship_parts else crew_lbl
            panel_text = self._status_text(by_id.get('navigation.gui_focus'))
            if ui_root is not None:
                try:
                    from native.hubs.ui_root import (
                        format_external_panel_summary,
                        format_map_ui_summary,
                        format_mission_board_summary,
                        format_outfitting_header,
                        format_powerplay_summary,
                        format_station_menu_summary,
                    )
                    gf_val = by_id['navigation.gui_focus'].value if by_id.get('navigation.gui_focus') is not None else None
                    extra_panel = ''
                    if gf_val != 0:
                        if gf_val == 2 and getattr(ui_root, 'external_panel', None) is not None:
                            extra_panel = format_external_panel_summary(ui_root.external_panel)
                        elif gf_val in (6, 7, 8) and getattr(ui_root, 'map_ui', None) is not None:
                            extra_panel = format_map_ui_summary(ui_root.map_ui)
                        elif gf_val == 11 and getattr(ui_root, 'codex', None) is not None:
                            cx = ui_root.codex
                            extra_panel = cx.article_title or cx.active_section
                        elif gf_val == 5:
                            if getattr(ui_root, 'outfitting', None) is not None:
                                extra_panel = format_outfitting_header(ui_root.outfitting)
                            elif getattr(ui_root, 'mission_board', None) is not None:
                                extra_panel = format_mission_board_summary(ui_root.mission_board)
                            elif getattr(ui_root, 'station_menu', None) is not None:
                                extra_panel = format_station_menu_summary(ui_root.station_menu)
                        elif gf_val is None:
                            if getattr(ui_root, 'outfitting', None) is not None:
                                extra_panel = format_outfitting_header(ui_root.outfitting)
                            elif getattr(ui_root, 'powerplay', None) is not None:
                                extra_panel = format_powerplay_summary(ui_root.powerplay)
                            elif getattr(ui_root, 'station_menu', None) is not None:
                                extra_panel = format_station_menu_summary(ui_root.station_menu)
                            elif getattr(ui_root, 'map_ui', None) is not None:
                                extra_panel = format_map_ui_summary(ui_root.map_ui)
                        elif getattr(ui_root, 'powerplay', None) is not None and gf_val == 1:
                            extra_panel = format_powerplay_summary(ui_root.powerplay)
                    if extra_panel:
                        panel_text = f'{panel_text}, {extra_panel}'
                except Exception:
                    pass
            summary_items = [
                DashboardItem('sum.vehicle', pick('탑승 상태', 'Vehicle'), self._status_text(by_id.get('context.vehicle'))),
            ]
            veh_entry = by_id.get('context.vehicle')
            humanoid_snap = self._call_snapshot_getter(self._humanoid_snapshot_getter)
            if (veh_entry is not None and veh_entry.value == 'on_foot') or getattr(humanoid_snap, 'on_foot', False):
                from .onfoot_scanner import format_onfoot_dashboard_summary
                summary_items.append(DashboardItem(
                    'sum.onfoot', pick('도보 상태', 'On-foot status'),
                    format_onfoot_dashboard_summary(humanoid_snap, ui_root),
                ))
            summary_items.extend([
                DashboardItem('sum.panel', pick('현재 패널', 'Active panel'), panel_text),
                DashboardItem('sum.ship', pick('함선', 'Ship'), ship_text),
                DashboardItem('sum.location', pick('현재 위치', 'Location'), loc_text, detail_text=loc_detail),
                DashboardItem('sum.flight', pick('비행 상태', 'Flight status'), flight_text),
                DashboardItem('sum.warnings', pick('경고', 'Warnings'), warn_text),
            ])
            return summary_items
        if cat_id == 'controls':
            items = []
            ko_mode = is_korean()
            vehicle_val = state_entry_value(by_id.get('context.vehicle'))
            active_ctx = 'srv' if vehicle_val == 'srv' else 'ship'
            specs = _SRV_CONTROLLABLE_SPECS if active_ctx == 'srv' else _CONTROLLABLE_SPECS
            ship_state = self._ship_state_snapshot()
            ship_assist = getattr(ship_state, 'assist', None) if ship_state is not None else None
            for item_id, label_ko, label_en, state_key, action_name, bool_pairs in specs:
                label = label_ko if ko_mode else label_en
                bool_labels = (bool_pairs[0] if ko_mode else bool_pairs[1]) if bool_pairs is not None else None
                if (
                    state_key == 'controls.night_vision'
                    and ship_assist is not None
                    and bool_labels is not None
                    and not self._entry_current(by_id.get(state_key))
                ):
                    state_val = bool_labels[0] if ship_assist.night_vision_enabled else bool_labels[1]
                else:
                    state_val = (
                        self._status_text(by_id.get(state_key), bool_labels=bool_labels)
                        if state_key
                        else pick('실행 명령', 'Command')
                    )
                if item_id == 'ctrl.srv_turret' and self._entry_flag_true(by_id.get('controls.srv_turret_retracted')):
                    state_val = f"{state_val}, {pick('포탑 수납됨', 'turret retracted')}"
                binding = self._lookup_binding(action_name, active_ctx)
                if binding is not None:
                    formatted_key = format_binding_entry(binding)
                    if binding.get('key') == 'Key_Insert' and not binding.get('modifiers'):
                        key_hint = t(
                            '키 {k} (NVDA 보조키 충돌 가능, 키 변경 권장)',
                            'Key {k} (may conflict with NVDA modifier key, rebinding recommended)',
                            k=formatted_key,
                        )
                    else:
                        key_hint = t('키 {k}', 'Key {k}', k=formatted_key)
                else:
                    key_hint = pick(
                        '키 미지정, 우측 내부 패널에서 조작',
                        'Unbound, operate from right internal panel',
                    )
                items.append(DashboardItem(
                    item_id, label, f'{state_val}, {key_hint}',
                    action_name=action_name, action_context=active_ctx,
                ))
                if item_id == 'ctrl.stop_speed':
                    items.extend(build_celestial_safety_dashboard_items(
                        DashboardItem,
                        celestial_settings_getter=self._celestial_settings_getter,
                        on_cycle_celestial_setting=self._on_cycle_celestial_setting,
                        post_jump_avoidance_getter=self._post_jump_avoidance_getter,
                        on_toggle_post_jump_avoidance=self._on_toggle_post_jump_avoidance,
                    ))
            return items
        if cat_id == 'ship':
            ship_state = self._ship_state_snapshot()
            ship_fuel = getattr(ship_state, 'fuel', None) if ship_state is not None else None
            main_f = self._status_text(by_id.get('fuel.main'))
            if ship_fuel is not None and not self._entry_current(by_id.get('fuel.main')):
                main_f = format_tons(ship_fuel.main_current)
            res_f = self._status_text(by_id.get('fuel.reservoir'))
            if ship_fuel is not None and not self._entry_current(by_id.get('fuel.reservoir')):
                res_f = format_tons(ship_fuel.reservoir_current)
            cap_f = self._status_text(by_id.get('ship.fuel_capacity'))
            if ship_fuel is not None and ship_fuel.main_capacity > 0.0 and not self._entry_current(by_id.get('ship.fuel_capacity')):
                cap_f = format_tons(ship_fuel.main_capacity)
            scoop_e = by_id.get('flight.scooping_fuel')
            scoop_suffix = pick(', 연료 스쿠핑 중', ', fuel scooping') if (scoop_e and scoop_e.value is True) else ''
            burn_suffix = ''
            if ship_fuel is not None and ship_fuel.burn_rate_t_per_hr is not None and ship_fuel.burn_rate_t_per_hr > 0.01:
                burn_suffix = t(
                    ', 소모 {r}t/h',
                    ', burn {r} t/h',
                    r=f'{ship_fuel.burn_rate_t_per_hr:.2f}',
                )
            fuel_text = t(
                '주 연료 {m}, 보조 {r}, 최대 {c}{b}{s}',
                'Main {m}, reservoir {r}, capacity {c}{b}{s}',
                m=main_f, r=res_f, c=cap_f, b=burn_suffix, s=scoop_suffix,
            )
            loadout_mods = self.engine.loadout_modules()
            if loadout_mods:
                snap_mods: list[dict[str, Any]] = []
            else:
                mod_snap = self.engine.companion_snapshot('ModulesInfo')
                snap_mods = (
                    [m for m in mod_snap['Modules'] if isinstance(m, dict)]
                    if mod_snap and isinstance(mod_snap.get('Modules'), list)
                    else []
                )
            has_mods = bool(loadout_mods or snap_mods)
            mod_text, mod_detail = _summarize_installed_modules(loadout_mods, snap_mods)
            rt_faults = self._runtime_module_faults()
            if rt_faults:
                rt_note = t(
                    '실시간 이상: {faults}',
                    'Live faults: {faults}',
                    faults=', '.join(rt_faults[:3]),
                )
                mod_text = f'{rt_note}, {mod_text}' if has_mods else rt_note
                mod_detail = f'{rt_note} / {mod_detail}' if mod_detail else rt_note
            hud = self._hud_snapshot
            def _vital_txt(hud_attr: str, sid: str, view_attr: str, pct_attr: str) -> str:
                raw_h = getattr(hud, hud_attr, None) if hud is not None else None
                if isinstance(raw_h, str) and any(ch.isdigit() for ch in raw_h):
                    return raw_h
                pct = getattr(getattr(ship_state, view_attr, None), pct_attr, None) if ship_state is not None else None
                if not self._entry_current(by_id.get(sid)) and not isinstance(pct, bool) and isinstance(pct, (int, float)) and pct == pct and 0.0 <= pct < 1e6:
                    return f'{int(round(pct))}%'
                return str(raw_h) if raw_h else self._status_text(by_id.get(sid))
            shield_val = _vital_txt('shield_text', 'vehicle.shield', 'defence', 'shield_percent')
            hull_val = _vital_txt('hull_text', 'vehicle.hull', 'defence', 'hull_percent')
            heat_val = _vital_txt('heat_text', 'vehicle.heat', 'heat', 'heat_percent')
            shields_up_txt = self._status_text(
                by_id.get('vehicle.shields_up'),
                bool_labels=(pick('켜짐', 'up'), pick('꺼짐', 'down')),
            )
            overheat_txt = self._status_text(
                by_id.get('warning.overheating'),
                bool_labels=(pick('발생', 'active'), pick('없음', 'none')),
            )
            return [
                DashboardItem('ship.fuel', pick('연료', 'Fuel'), fuel_text),
                DashboardItem(
                    'ship.shields',
                    pick('보호막', 'Shields'),
                    t('{up} (연속 잔량 {val})', '{up} (strength {val})', up=shields_up_txt, val=shield_val),
                ),
                DashboardItem(
                    'ship.hull',
                    pick('선체와 열', 'Hull and heat'),
                    t(
                        '선체 {hull}, 열 {heat}, 과열 경고 {ov}',
                        'Hull {hull}, heat {heat}, overheating alert {ov}',
                        hull=hull_val, heat=heat_val, ov=overheat_txt,
                    ),
                ),
                DashboardItem('ship.pips', pick('전력 배분', 'Power distribution'), self._status_text(by_id.get('controls.pips'))),
                DashboardItem('ship.fire_group', pick('사격 그룹', 'Fire group'), self._status_text(by_id.get('controls.fire_group'))),
                DashboardItem('ship.modules', pick('장착 모듈', 'Installed modules'), mod_text, detail_text=mod_detail),
                DashboardItem('ship.balance', pick('보유 크레딧', 'Balance'), self._status_text(by_id.get('commander.balance'))),
                DashboardItem('ship.legal', pick('법적 상태', 'Legal state'), self._format_legal_state(by_id.get('commander.legal_state'))),
            ]
        if cat_id == 'navigation':
            star_e = by_id.get('navigation.next_jump_star_class')
            star_class = star_e.value if star_e and star_e.status in {'current', 'last_known'} else None
            scoop_note = ''
            if isinstance(star_class, str) and star_class.strip():
                scoop_note = (
                    pick(', 연료 보충 가능', ', scoopable')
                    if star_class.strip().split('_', 1)[0].upper() in SCOOPABLE_STAR_CLASSES
                    else pick(', 연료 보충 불가', ', non-scoopable')
                )
            next_sys = self._status_text(by_id.get('navigation.next_jump_system'))
            rem_jumps = self._status_text(by_id.get('navigation.remaining_jumps'))
            route_snap = self.engine.companion_snapshot('NavRoute')
            route_text = pick('설정된 항로 없음', 'No plotted route')
            if route_snap and isinstance(route_snap.get('Route'), list) and route_snap['Route']:
                route = route_snap['Route']
                dest_name = route[-1].get('StarSystem') or pick('알 수 없음', 'Unknown')
                hops = len(route) - 1
                route_text = t(
                    '{hops}회 경유, 최종 목적지 {dest}',
                    '{hops_en}, final destination {dest}',
                    hops=hops,
                    hops_en=plural_en(hops, 'jump'),
                    dest=dest_name,
                )
            elif route_snap is None:
                ui_root = self._ui_root_snapshot()
                map_v = getattr(ui_root, 'map_ui', None) if ui_root is not None else None
                if map_v is not None and map_v.route_destination:
                    if map_v.route_jumps is not None:
                        route_text = t(
                            '{hops}회 경유, 최종 목적지 {dest}',
                            '{hops_en}, final destination {dest}',
                            hops=map_v.route_jumps,
                            hops_en=plural_en(map_v.route_jumps, 'jump'),
                            dest=map_v.route_destination,
                        )
                    else:
                        route_text = t(
                            '최종 목적지 {dest}',
                            'Final destination {dest}',
                            dest=map_v.route_destination,
                        )
            fsd_parts = []
            for key, lbl_ko, lbl_en in (
                ('flight.mass_locked', '질량 잠금', 'Mass locked'),
                ('flight.fsd_charging', 'FSD 충전 중', 'FSD charging'),
                ('flight.fsd_hyperdrive_charging', '하이퍼스페이스 충전 중', 'Hyperspace charging'),
                ('flight.supercruise_overcharge', '슈퍼크루즈 과충전(SCO)', 'Supercruise Overcharge'),
                ('flight.supercruise_assist', '슈퍼크루즈 어시스트', 'Supercruise Assist'),
                ('flight.fsd_cooldown', 'FSD 냉각 중', 'FSD cooldown'),
                ('flight.glide_mode', '글라이드 모드', 'Glide mode'),
            ):
                if self._entry_flag_true(by_id.get(key)):
                    fsd_parts.append(pick(lbl_ko, lbl_en))
            fsd_text = ', '.join(fsd_parts) if fsd_parts else pick('대기', 'Ready')
            dock_text = self._status_text(by_id.get('docking.status'))
            pad_e = by_id.get('docking.pad')
            if pad_e and pad_e.status in {'current', 'last_known'} and pad_e.value is not None:
                dock_text += t(', {pad}번 패드', ', pad {pad}', pad=pad_e.value)
            denied_e = by_id.get('docking.denied_reason')
            if denied_e and denied_e.status in {'current', 'last_known'} and (reason := docking_denied_reason(denied_e.value)):
                dock_text += t(', 사유 {reason}', ', reason {reason}', reason=reason)
            ship_state = self._ship_state_snapshot()
            ship_assist = getattr(ship_state, 'assist', None) if ship_state is not None else None
            has_native_alt = (
                not self._entry_current(by_id.get('position.altitude'))
                and ship_assist is not None
                and ship_assist.has_native_altitude
                and ship_assist.native_altitude_m is not None
            )
            pos_ids = ('position.heading', 'position.altitude', 'position.latitude', 'position.longitude')
            if not has_native_alt and not any(self._entry_available(by_id.get(pid)) for pid in pos_ids):
                # In space (no HasLatLong and no native altitude) speak one concise fact instead of four "unavailable".
                pos_text = pick('행성 좌표 없음', 'No planetary coordinates')
            else:
                alt_text = (
                    _format_scalar_unit(_fmt_num(ship_assist.native_altitude_m), 'm')
                    if has_native_alt
                    else self._status_text(by_id.get('position.altitude'))
                )
                pos_text = t(
                    '방위 {hdg}, 고도 {alt}, 위도 {lat}, 경도 {lon}',
                    'Heading {hdg}, altitude {alt}, latitude {lat}, longitude {lon}',
                    hdg=self._status_text(by_id.get('position.heading')),
                    alt=alt_text,
                    lat=self._status_text(by_id.get('position.latitude')),
                    lon=self._status_text(by_id.get('position.longitude')),
                )
            dest_entry = by_id.get('navigation.destination')
            dest_available = self._entry_available(dest_entry)
            dest_text = self._status_text(dest_entry)
            hud = self._hud_snapshot
            nav_t = getattr(ship_state, 'nav_target', None) if ship_state is not None else None
            if hud is not None and getattr(hud, 'target_distance', None):
                hud_name = getattr(hud, 'target_name', None)
                if not dest_available and hud_name:
                    dest_text = t('{name}, 거리 {dist}', '{name}, distance {dist}', name=hud_name, dist=hud.target_distance)
                else:
                    dest_text = t('{dest}, 거리 {dist}', '{dest}, distance {dist}', dest=dest_text, dist=hud.target_distance)
                if nav_t is not None and getattr(nav_t, 'has_locked_target', False):
                    if getattr(nav_t, 'safe_disengage_ready', False):
                        dest_text = f"{dest_text}, {pick('안전 해제 가능', 'Safe disengage ready')}"
                    elif getattr(nav_t, 'speed_too_fast', False):
                        dest_text = f"{dest_text}, {pick('감속 필요', 'Slow down')}"
            elif nav_t is not None and getattr(nav_t, 'has_locked_target', False):
                from native.hubs.ship_state import format_nav_distance
                dist_str = format_nav_distance(getattr(nav_t, 'best_distance_m', None))
                if not dest_available and nav_t.target_name:
                    dest_text = nav_t.target_name
                if dist_str:
                    dest_text = t('{dest}, 거리 {dist}', '{dest}, distance {dist}', dest=dest_text, dist=dist_str)
                if getattr(nav_t, 'safe_disengage_ready', False):
                    dest_text = f"{dest_text}, {pick('안전 해제 가능', 'Safe disengage ready')}"
                elif getattr(nav_t, 'speed_too_fast', False):
                    dest_text = f"{dest_text}, {pick('감속 필요', 'Slow down')}"
            nav_items = [
                DashboardItem('nav.destination', pick('목적지', 'Destination'), dest_text),
                DashboardItem(
                    'nav.next_jump',
                    pick('다음 도약', 'Next jump'),
                    t(
                        '{sys}, 항성 {star}{scoop}, 남은 도약 {rem}',
                        '{sys}, star class {star}{scoop}, remaining {rem}',
                        sys=next_sys,
                        star=star_class or pick('확인 불가', 'Unavailable'),
                        scoop=scoop_note,
                        rem=rem_jumps,
                    ),
                ),
                DashboardItem('nav.route', pick('항로', 'Route'), route_text),
                DashboardItem('nav.fsd', pick('FSD 상태', 'FSD status'), fsd_text),
                DashboardItem('nav.docking', pick('도킹 절차', 'Docking'), dock_text),
                DashboardItem('nav.position', pick('행성 좌표', 'Planetary coordinates'), pos_text),
            ]
            orb = self._call_snapshot_getter(self._orbital_snapshot_getter)
            if orb is not None and getattr(orb, 'active', False):
                from native.hubs.scaleform import format_orbital_hud
                body_e = by_id.get('location.body')
                body_nm = body_e.value if (body_e and body_e.status in {'current', 'last_known'} and isinstance(body_e.value, str)) else None
                ml_e = by_id.get('flight.mass_locked')
                ml_v = (ml_e.value is True) if (ml_e and ml_e.status in {'current', 'last_known'}) else None
                gl_e = by_id.get('flight.glide_mode')
                gl_v = bool(gl_e and gl_e.status in {'current', 'last_known'} and gl_e.value is True)
                orb_text = format_orbital_hud(orb, body_name=body_nm, mass_locked=ml_v, glide_mode=gl_v)
                nav_items.append(DashboardItem('nav.orbital', pick('행성 자세', 'Planetary attitude'), orb_text))
            return nav_items
        if cat_id == 'target':
            warnings = [e.label for k, e in by_id.items() if k.startswith('warning.')
                        and e.status == 'current' and e.value is True]
            legal_e = by_id.get('commander.legal_state')
            legal_val = state_entry_value(legal_e)
            if isinstance(legal_val, str) and legal_val.strip() in _WARNING_LEGAL_STATES:
                raw_legal = legal_val.strip()
                legal_disp = _LEGAL_STATE_LABELS.get(raw_legal, raw_legal)
                warnings.append(t('법적 상태: {state}', 'Legal state: {state}', state=legal_disp))
            rt_faults = self._runtime_module_faults()
            if rt_faults:
                warnings.append(t(
                    '실시간 모듈 이상: {faults}',
                    'Live module faults: {faults}',
                    faults=', '.join(rt_faults[:3]),
                ))
            mod_disabled, mod_damaged, _ = find_module_issues(self.engine.loadout_modules())
            if mod_disabled:
                warnings.append(t(
                    '비활성 모듈: {mods}',
                    'Disabled modules: {mods}',
                    mods=', '.join(mod_disabled[:3]),
                ))
            if mod_damaged:
                warnings.append(t(
                    '손상 모듈: {mods}',
                    'Damaged modules: {mods}',
                    mods=', '.join(mod_damaged[:3]),
                ))
            ship_state = self._ship_state_snapshot()
            docked_warn = self._entry_flag_true(by_id.get('vehicle.docked'))
            if ship_state is not None:
                if getattr(ship_state, 'assist', None) is not None and ship_state.assist.is_being_scanned:
                    warnings.append(pick('함선 스캔 감지됨', 'Ship scan detected'))
                sc_view = getattr(ship_state, 'ship_computer', None)
                if sc_view is not None:
                    self._append_ship_computer_alerts(warnings, sc_view, docked=docked_warn)
            locked_e = by_id.get('target.locked')
            if locked_e and locked_e.status in {'current', 'last_known'} and locked_e.value is True:
                t_text = t(
                    '{ship}, 파일럿 {pilot}, 상태 {legal}, 보호막 {sh}, 선체 {hull}',
                    '{ship}, pilot {pilot}, status {legal}, shields {sh}, hull {hull}',
                    ship=self._status_text(by_id.get('target.ship')),
                    pilot=self._status_text(by_id.get('target.pilot')),
                    legal=self._status_text(by_id.get('target.legal_status')),
                    sh=self._status_text(by_id.get('target.shield_percent')),
                    hull=self._status_text(by_id.get('target.hull_percent')),
                )
                sub_text = t(
                    '{sub}, 잔량 {hp}',
                    '{sub}, health {hp}',
                    sub=self._status_text(by_id.get('target.subsystem')),
                    hp=self._status_text(by_id.get('target.subsystem_health')),
                )
            else:
                t_text = pick('선택된 표적 없음', 'No target selected')
                sub_text = pick('해당 없음', 'Not applicable')
            comms = self.engine.recent_comms()
            if comms:
                last = comms[-1]
                sender = last.get('from')
                comms_text = f'{sender}: {last["message"]}' if sender else last['message']
            else:
                comms_text = self._status_text(by_id.get('comms.last_message'))
            ship_msgs = list(self._recent_ship_messages())
            sc_view = getattr(ship_state, 'ship_computer', None) if ship_state is not None else None
            if not ship_msgs and sc_view is not None:
                from .ship_computer_monitor import is_benign_contact_chatter
                hub_msgs = [
                    m for m in (getattr(sc_view, 'recent_messages', ()) or ())
                    if not is_benign_contact_chatter(m)
                ]
                if hub_msgs:
                    ship_msgs = hub_msgs
                else:
                    latest_hub_msg = getattr(sc_view, 'latest_message', '')
                    if latest_hub_msg and not is_benign_contact_chatter(latest_hub_msg):
                        ship_msgs = [latest_hub_msg]
            sc_text = ship_msgs[-1] if ship_msgs else pick('최근 메시지 없음', 'No recent messages')
            sc_detail = ' / '.join(reversed(ship_msgs[-4:])) if len(ship_msgs) > 1 else None
            return [
                DashboardItem('tgt.warnings', pick('활성 경고', 'Active warnings'), ', '.join(warnings) if warnings else pick('없음', 'None')),
                DashboardItem('tgt.main', pick('현재 표적', 'Current target'), t_text),
                DashboardItem('tgt.subsystem', pick('지정 서브시스템', 'Targeted subsystem'), sub_text),
                DashboardItem('tgt.comms', pick('최근 통신', 'Recent comms'), comms_text),
                DashboardItem('tgt.ship_computer', pick('함선 컴퓨터', 'Ship computer'), sc_text, detail_text=sc_detail),
            ]
        if cat_id == 'cargo_missions':
            ui_root = self._ui_root_snapshot()
            ship_state = self._ship_state_snapshot()
            ship_cargo = getattr(ship_state, 'cargo', None) if ship_state is not None else None
            mass = self._status_text(by_id.get('cargo.mass'))
            if ship_cargo is not None and not self._entry_current(by_id.get('cargo.mass')):
                mass = format_tons(ship_cargo.used)
            cap = self._status_text(by_id.get('ship.cargo_capacity'))
            if not self._entry_current(by_id.get('ship.cargo_capacity')):
                if ship_cargo is not None and ship_cargo.capacity > 0:
                    cap = format_tons(ship_cargo.capacity)
                elif not self._entry_available(by_id.get('ship.cargo_capacity')):
                    mb_cap = (
                        getattr(getattr(ui_root, 'mission_board', None), 'cargo_capacity', '')
                        if ui_root is not None
                        else ''
                    )
                    if mb_cap:
                        cap = mb_cap
            cargo_snap = self.engine.companion_snapshot('Cargo')
            cargo_detail = None
            if cargo_snap and isinstance(cargo_snap.get('Inventory'), list):
                inv = [i for i in cargo_snap['Inventory'] if isinstance(i, dict) and i.get('Count', 0) > 0]
                if inv:
                    cargo_detail = ', '.join(
                        f"{self.engine.cargo_names.name(i)} {format_tons(i['Count'])}"
                        + (pick(' (도난)', ' (stolen)') if i.get('Stolen') else '')
                        for i in inv[:10]
                    )
                    cargo_text = t(
                        '{mass} / 최대 {cap}, {n}종류: {detail}',
                        '{mass} / {cap} max, {n_en}: {detail}',
                        mass=mass,
                        cap=cap,
                        n=len(inv),
                        n_en=plural_en(len(inv), 'item'),
                        detail=cargo_detail,
                    )
                else:
                    cargo_text = t(
                        '{mass} / 최대 {cap}, 적재 화물 없음',
                        '{mass} / {cap} max, cargo hold empty',
                        mass=mass,
                        cap=cap,
                    )
            else:
                cargo_text = t('{mass} / 최대 {cap}', '{mass} / {cap} max', mass=mass, cap=cap)
            missions = self.engine.active_missions()
            m_detail = None
            if missions:
                m_names = [_format_mission_name(m) for m in missions[:6]]
                m_text = t(
                    '{n}건: {names}',
                    '{n_en}: {names}',
                    n=len(missions),
                    n_en=plural_en(len(missions), 'mission'),
                    names=', '.join(m_names),
                )
                # Enter (activate) reads each mission's verified destination and remaining time;
                # the browse value above stays concise.
                try:
                    now_dt = self.engine._clock()
                except Exception:
                    now_dt = None
                m_detail = t(
                    '{n}건: {items}',
                    '{n_en}: {items}',
                    n=len(missions),
                    n_en=plural_en(len(missions), 'mission'),
                    items=' / '.join(_format_mission_detail(m, now_dt) for m in missions[:6]),
                )
            else:
                ep_view = getattr(ui_root, 'external_panel', None) if ui_root is not None else None
                mb_view = getattr(ui_root, 'mission_board', None) if ui_root is not None else None
                gf_val = by_id['navigation.gui_focus'].value if by_id.get('navigation.gui_focus') is not None else None
                mb_prog = getattr(mb_view, 'missions_progress', '') if mb_view is not None else ''
                mb_active_cnt = 0
                if isinstance(mb_prog, str) and '/' in mb_prog:
                    try:
                        mb_active_cnt = int(mb_prog.split('/', 1)[0].strip())
                    except ValueError:
                        mb_active_cnt = 0
                if ep_view is not None and ep_view.active_mission_count > 0:
                    if ep_view.mission_titles:
                        m_text = t(
                            '{n}건: {names}',
                            '{n_en}: {names}',
                            n=ep_view.active_mission_count,
                            n_en=plural_en(ep_view.active_mission_count, 'mission'),
                            names=', '.join(ep_view.mission_titles[:6]),
                        )
                    else:
                        try:
                            from native.hubs.ui_root import format_external_panel_summary
                            m_text = format_external_panel_summary(ep_view) or pick('진행 중인 임무 기록 없음', 'No active missions recorded')
                        except Exception:
                            m_text = pick('진행 중인 임무 기록 없음', 'No active missions recorded')
                elif gf_val != 0 and mb_active_cnt > 0:
                    m_text = t('진행 임무 {p}', 'Active missions {p}', p=mb_prog.strip())
                else:
                    m_text = pick('진행 중인 임무 기록 없음', 'No active missions recorded')
            return [
                DashboardItem('cm.cargo', pick('화물', 'Cargo'), cargo_text, detail_text=cargo_detail),
                DashboardItem('cm.missions', pick('임무', 'Missions'), m_text, detail_text=m_detail),
            ]
        if cat_id == 'universe_mining':
            return build_universe_category_for_dashboard(self, DashboardItem, by_id)
        return []

    @property
    def current_category_id(self) -> str:
        return self._CATEGORY_SPECS[self._cat_index][0]

    def _current_category(self) -> tuple[str, str]:
        cat_id, ko, en = self._CATEGORY_SPECS[self._cat_index]
        return cat_id, pick(ko, en)

    def _current_item(self) -> tuple[list[DashboardItem], int, DashboardItem]:
        cat_id, _ = self._current_category()
        items = self._build_category_items(cat_id)
        idx = min(self._item_indices.get(cat_id, 0), max(0, len(items) - 1))
        self._item_indices[cat_id] = idx
        return items, idx, items[idx]

    def _format_item(self, item: DashboardItem, idx: int, total: int, *, include_category: str | None = None) -> str:
        prefix = f'{include_category}. ' if include_category else ''
        return f'{prefix}{item.label}: {item.value_text}. {position_text(idx + 1, total)}'

    def open(self) -> DashboardResult:
        self._open = True
        _, cat_label = self._current_category()
        items, idx, item = self._current_item()
        text = pick('대시보드 열림. ', 'Dashboard opened. ') + self._format_item(
            item, idx, len(items), include_category=cat_label,
        )
        return DashboardResult((self._msg(text, 'open'),), opened=True)

    def close(self, *, silent: bool = False) -> DashboardResult:
        was_open = self._open
        self._open = False
        if silent or not was_open:
            return DashboardResult((), opened=False)
        return DashboardResult((self._msg(pick('대시보드 닫힘', 'Dashboard closed'), 'close'),), opened=False)

    def toggle(self) -> DashboardResult:
        return self.close() if self._open else self.open()

    def handle_command(self, command: str) -> DashboardResult:
        if command == 'toggle':
            return self.toggle()
        if command == 'close':
            return self.close()
        if not self._open:
            return DashboardResult(())
        if command in {'up', 'down'}:
            cat_id, _ = self._current_category()
            items = self._build_category_items(cat_id)
            cur = self._item_indices.get(cat_id, 0)
            nxt = (cur - 1) % len(items) if command == 'up' else (cur + 1) % len(items)
            self._item_indices[cat_id] = nxt
            return DashboardResult((self._msg(self._format_item(items[nxt], nxt, len(items)), 'move'),))
        if command in {'left', 'right'}:
            n_cats = len(self._CATEGORY_SPECS)
            self._cat_index = (self._cat_index - 1) % n_cats if command == 'left' else (self._cat_index + 1) % n_cats
            _, cat_label = self._current_category()
            items, idx, item = self._current_item()
            return DashboardResult((self._msg(self._format_item(item, idx, len(items), include_category=cat_label), 'category'),))
        if command == 'activate':
            items, idx, item = self._current_item()
            if item.action_name is None:
                text = f'{item.label}: {item.detail_text or item.value_text}'
                return DashboardResult((self._msg(text, 'detail'),))
            safety_msg = handle_celestial_safety_dashboard_action(
                item.action_name,
                on_cycle_celestial_setting=self._on_cycle_celestial_setting,
                on_toggle_post_jump_avoidance=self._on_toggle_post_jump_avoidance,
            )
            if safety_msg is not None:
                return DashboardResult((self._msg(safety_msg, 'action'),))
            binding = self._lookup_binding(item.action_name, item.action_context)
            if binding is None:
                text = t(
                    '{label}에 키보드 단축키가 지정되어 있지 않습니다. 우측 내부 패널 또는 키 설정에서 조작하십시오.',
                    'No keyboard binding is set for {label}. Operate it from the right internal panel or bind a key in controls.',
                    label=item.label,
                )
                return DashboardResult((self._msg(text, 'unbound', INFO),))
            req = ShipActionRequest(
                action_name=item.action_name,
                context=item.action_context,
                label=item.label,
                key=binding['key'],
                modifiers=tuple(binding.get('modifiers', ())),
                display_key=format_binding_entry(binding),
            )
            if item.action_name in _PANEL_FOCUS_ACTIONS:
                self._open = False
                return DashboardResult((self._msg(
                    t('{label}, 대시보드 닫힘', '{label}, dashboard closed', label=item.label),
                    'action',
                ),), action=req, opened=False)
            return DashboardResult((self._msg(
                t('{label} 실행', 'Executed {label}', label=item.label),
                'action',
            ),), action=req)
        if command.startswith('quick:'):
            topic = command.split(':', 1)[1]
            return DashboardResult((self._msg(self._quick_read(topic), f'quick_{topic}'),))
        return DashboardResult(())

    def _quick_read(self, topic: str) -> str:
        if topic == 'help':
            return dashboard_help_text()
        by_id = self._by_id()
        if topic == 'fuel':
            ship_items = self._build_category_items('ship', by_id=by_id)
            return f'{ship_items[0].label}: {ship_items[0].value_text}'
        if topic == 'shields':
            ship_items = self._build_category_items('ship', by_id=by_id)
            return f'{ship_items[1].label}: {ship_items[1].value_text}'
        if topic == 'hull_heat':
            ship_items = self._build_category_items('ship', by_id=by_id)
            return ship_items[2].value_text
        if topic == 'pips':
            return t('전력 배분: {val}', 'Power distribution: {val}', val=self._status_text(by_id.get('controls.pips')))
        if topic == 'systems':
            ko_mode = is_korean()
            ship_state = self._ship_state_snapshot()
            ship_assist = getattr(ship_state, 'assist', None) if ship_state is not None else None
            specs = (
                ('착륙장치', 'Landing gear', 'controls.landing_gear', ('전개', '수납'), ('deployed', 'retracted')),
                ('하드포인트', 'Hardpoints', 'controls.hardpoints', ('전개', '수납'), ('deployed', 'retracted')),
                ('스쿠프', 'Cargo scoop', 'controls.cargo_scoop', ('전개', '수납'), ('deployed', 'retracted')),
                ('비행보조', 'Flight assist', 'controls.flight_assist', ('켜짐', '꺼짐'), ('on', 'off')),
                ('HUD', 'HUD', 'controls.hud_analysis_mode', ('분석', '전투'), ('Analysis', 'Combat')),
                ('라이트', 'Lights', 'controls.lights', ('켜짐', '꺼짐'), ('on', 'off')),
                ('야간투시', 'Night vision', 'controls.night_vision', ('켜짐', '꺼짐'), ('on', 'off')),
                ('사일런트', 'Silent running', 'controls.silent_running', ('켜짐', '꺼짐'), ('on', 'off')),
            )
            parts = []
            for lbl_ko, lbl_en, k, bl_ko, bl_en in specs:
                bl = bl_ko if ko_mode else bl_en
                if k == 'controls.night_vision' and ship_assist is not None and not self._entry_current(by_id.get(k)):
                    val_txt = bl[0] if ship_assist.night_vision_enabled else bl[1]
                else:
                    val_txt = self._status_text(by_id.get(k), bool_labels=bl)
                parts.append(f'{lbl_ko if ko_mode else lbl_en} {val_txt}')
            return pick('함선 시스템: ', 'Ship systems: ') + ', '.join(parts)
        if topic == 'target':
            items = self._build_category_items('target', by_id=by_id)
            return f'{items[1].label}: {items[1].value_text}. {items[2].label}: {items[2].value_text}'
        if topic == 'navigation':
            items = self._build_category_items('navigation', by_id=by_id)
            return f'{items[0].label}: {items[0].value_text}. {items[1].label}: {items[1].value_text}. {items[3].label}: {items[3].value_text}'
        if topic == 'location':
            items = self._build_category_items('summary', by_id=by_id)
            nav_items = self._build_category_items('navigation', by_id=by_id)
            return f'{items[3].label}: {items[3].value_text}. {nav_items[4].label}: {nav_items[4].value_text}'
        if topic == 'cargo':
            return self._build_category_items('cargo_missions', by_id=by_id)[0].value_text
        if topic == 'missions':
            return self._build_category_items('cargo_missions', by_id=by_id)[1].value_text
        if topic == 'warnings':
            return t('경고: {val}', 'Warnings: {val}', val=self._build_category_items('target', by_id=by_id)[0].value_text)
        if topic == 'comms':
            return t('최근 통신: {val}', 'Recent comms: {val}', val=self._build_category_items('target', by_id=by_id)[3].value_text)
        if topic == 'position':
            return t('좌표: {val}', 'Coordinates: {val}', val=self._build_category_items('navigation', by_id=by_id)[5].value_text)
        if topic == 'universe':
            return format_universe_quick_read(self, by_id)
        return pick('확인할 수 없는 바로 읽기 항목입니다.', 'Unknown quick-read topic.')
