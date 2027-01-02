"""Mode-managed 4-slot keyboard-only preset for Elite Dangerous Live 4.x.

Generates a non-destructive custom ``.binds`` preset (``EliteAccessKeyboard``)
in the user's official Elite Dangerous Options/Bindings directory based on the
active ship bindings (or ``KeyboardMouseOnly.binds``), activating it for all
four slots (``general``, ``ship``, ``srv``, and ``on_foot``) while backing up
``StartPreset.4.start`` for one-command restoration.

Covers ship flight/combat/navigation, FSS/DSS exploration, SRV driving/turret
controls, Odyssey on-foot keyboard-only arrow turning (relocating Walk off '/'
and Item Wheel off Left Alt so the '/' dashboard and Left Alt hotkeys stay
conflict-free on foot), NVDA key-conflict removal (Insert / Numpad), safety
unbinds for cargo jettison, and mouse-drift axis disabling. Stick, throttle
and gamepad inputs are kept, and the preset file is backed up before it is
replaced.

Never modifies game installation files.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from . import i18n
from .environment import bindings_directory, discover_install, read_bindings
from .onfoot_preset_specs import ONFOOT_HUMANOID_SENSITIVITY_VALUES, build_onfoot_preset_specs
from .preset_controllers import ControllerInputs, collect_controller_inputs, restore_controller_inputs


PRESET_NAME = 'EliteAccessKeyboard'
PRESET_MAJOR = '4'
PRESET_MINOR = '2'
PRESET_FILENAME = f'{PRESET_NAME}.{PRESET_MAJOR}.{PRESET_MINOR}.binds'
BACKUP_FILENAME = 'StartPreset.4.start.elite-access-backup'

# Slots in StartPreset.4.start: 0=general, 1=ship, 2=srv, 3=on_foot.
MANAGED_CONTEXTS: tuple[str, ...] = ('general', 'ship', 'srv', 'on_foot')
_MANAGED_SLOT_INDICES: tuple[int, ...] = (0, 1, 2, 3)

# Mouse axis modes cleared to '' so cursor movement or accidental trackpad touch
# never causes continuous virtual-joystick drift in keyboard-only play.
MOUSE_DRIFT_AXIS_TAGS: tuple[str, ...] = (
    'MouseXMode',
    'MouseYMode',
    'FSSMouseXMode',
    'FSSMouseYMode',
    'SAAThirdPersonMouseXMode',
    'SAAThirdPersonMouseYMode',
    'MouseBuggySteeringXMode',
    'MouseBuggyRollingXMode',
    'MouseBuggyYMode',
    'MouseTurretXMode',
    'MouseTurretYMode',
    'MouseHumanoidXMode',
    'MouseHumanoidYMode',
)


@dataclass(frozen=True)
class PresetBindingSpec:
    action: str
    key: str
    label_kr: str
    display_key: str
    clear_secondary: bool = False
    preserve_primary_as_secondary: bool = False
    context: str = 'ship'
    modifiers: tuple[str, ...] = ()
    unbind: bool = False
    label_en: str = ''
    secondary_key: str = ''


# Curated zero-conflict keyboard-only v2 layout over KeyboardMouseOnly across
# general (UI/FSS/DSS/maps), ship (flight/combat/SLF), and srv contexts.
# Design: right-hand 3-axis rotation (I/K Pitch, J/L Yaw, U/O Roll), left-hand
# 3-axis thrust & throttle (W/S, A/D, R/F, X, Tab), panels 1..4 stock, left-hand
# combat/throttle chords on Left Shift, right-hand FSD & deployment toggles on
# Left Ctrl (eliminating dogfight Left Shift + U/O/J/K/L accidental triggers).
KEYBOARD_PRESET_SPECS: tuple[PresetBindingSpec, ...] = (
    # --- Right-hand 3-axis rotation & left-hand 3-axis lateral thrust ---
    PresetBindingSpec('PitchUpButton', 'Key_I', '기수 올리기 (Pitch Up)', 'I', label_en='Pitch Up'),
    PresetBindingSpec('PitchDownButton', 'Key_K', '기수 내리기 (Pitch Down)', 'K', label_en='Pitch Down'),
    PresetBindingSpec('YawLeftButton', 'Key_J', '왼쪽 요 (Yaw Left)', 'J', label_en='Yaw Left'),
    PresetBindingSpec('YawRightButton', 'Key_L', '오른쪽 요 (Yaw Right)', 'L', label_en='Yaw Right'),
    PresetBindingSpec('RollLeftButton', 'Key_U', '왼쪽 롤 (Roll Left)', 'U', label_en='Roll Left'),
    PresetBindingSpec('RollRightButton', 'Key_O', '오른쪽 롤 (Roll Right)', 'O', label_en='Roll Right'),
    PresetBindingSpec('LeftThrustButton', 'Key_A', '왼쪽 횡추진 (Lateral Left)', 'A', label_en='Lateral Thrust Left'),
    PresetBindingSpec('RightThrustButton', 'Key_D', '오른쪽 횡추진 (Lateral Right)', 'D', label_en='Lateral Thrust Right'),
    # --- Throttle presets (Left Shift + 1..4) ---
    PresetBindingSpec(
        'SetSpeed25', 'Key_1', '스로틀 25%', 'Shift+1',
        modifiers=('Key_LeftShift',), label_en='Set Speed 25%',
    ),
    PresetBindingSpec(
        'SetSpeed50', 'Key_2', '스로틀 50%', 'Shift+2',
        modifiers=('Key_LeftShift',), label_en='Set Speed 50%',
    ),
    PresetBindingSpec(
        'SetSpeed75', 'Key_3', '스로틀 75% (슈퍼크루즈 7초 감속)', 'Shift+3',
        modifiers=('Key_LeftShift',), label_en='Set Speed 75% (Supercruise 7s Decel)',
    ),
    PresetBindingSpec(
        'SetSpeed100', 'Key_4', '스로틀 100%', 'Shift+4',
        modifiers=('Key_LeftShift',), label_en='Set Speed 100%',
    ),
    # --- Weapons & primary scanning ---
    PresetBindingSpec(
        'PrimaryFire', 'Key_Space', '1차 발사 / 스캔 (Primary Fire)', 'Space',
        preserve_primary_as_secondary=True,
        label_en='Primary Fire / Scan',
    ),
    PresetBindingSpec(
        'SecondaryFire', 'Key_B', '2차 발사 (Secondary Fire)', 'B',
        preserve_primary_as_secondary=True,
        label_en='Secondary Fire',
    ),
    # --- FSD & right-hand ship toggles on Left Ctrl (avoids Shift + U/O/J/K/L dogfight collisions) ---
    PresetBindingSpec(
        'HyperSuperCombination', 'Key_J', '통합 FSD (성계 도약 / 슈퍼크루즈)', 'Ctrl+J',
        modifiers=('Key_LeftControl',), label_en='Frame Shift Drive (Jump / Supercruise)',
    ),
    PresetBindingSpec(
        'Supercruise', 'Key_H', '슈퍼크루즈 단독 진입', 'Ctrl+H',
        modifiers=('Key_LeftControl',), label_en='Supercruise (standalone)',
    ),
    PresetBindingSpec(
        'TargetNextRouteSystem', 'Key_K', '항로의 다음 성계 표적 복구', 'Ctrl+K',
        modifiers=('Key_LeftControl',), label_en='Target Next System in Route',
    ),
    PresetBindingSpec(
        'LandingGearToggle', 'Key_L', '착륙 장치 전개/수납', 'Ctrl+L',
        modifiers=('Key_LeftControl',), label_en='Landing Gear Toggle',
    ),
    PresetBindingSpec(
        'DeployHardpointToggle', 'Key_U', '하드포인트 전개/수납', 'Ctrl+U',
        modifiers=('Key_LeftControl',), label_en='Deploy / Retract Hardpoints',
    ),
    PresetBindingSpec(
        # The game takes this key only while its message about a new discovery is on the screen.
        'OpenCodexGoToDiscovery', 'Key_O', '새 코덱스 발견 열기', 'Ctrl+O',
        context='general',
        modifiers=('Key_LeftControl',), label_en='Open New Codex Discovery',
    ),
    # --- Left-hand system toggles & safety locks (Left Shift) ---
    PresetBindingSpec(
        'ToggleCargoScoop', 'Key_SemiColon', '화물 스쿠프 전개/수납', 'Shift+;',
        modifiers=('Key_LeftShift',), label_en='Toggle Cargo Scoop',
    ),
    PresetBindingSpec(
        'PlayerHUDModeToggle', 'Key_M', 'HUD 전투/분석 모드 전환', 'Shift+M',
        modifiers=('Key_LeftShift',), label_en='Switch Cockpit Mode (Combat / Analysis)',
    ),
    PresetBindingSpec(
        'ToggleFlightAssist', 'Key_Z', '비행 보조(FA) 전환', 'Shift+Z',
        modifiers=('Key_LeftShift',), label_en='Toggle Flight Assist',
    ),
    PresetBindingSpec(
        'ToggleButtonUpInput', 'Key_Delete', '사일런트 러닝 전환 (안전잠금)', 'Shift+Delete',
        modifiers=('Key_LeftShift',), label_en='Toggle Silent Running (safety guard)',
    ),
    # --- Defensive utilities (Left Shift + bottom row X C V B) ---
    PresetBindingSpec(
        'DeployHeatSink', 'Key_X', '히트싱크 발사', 'Shift+X',
        modifiers=('Key_LeftShift',), label_en='Deploy Heat Sink',
    ),
    PresetBindingSpec(
        'FireChaffLauncher', 'Key_C', '채프 발사', 'Shift+C',
        modifiers=('Key_LeftShift',), label_en='Fire Chaff Launcher',
    ),
    PresetBindingSpec(
        'UseShieldCell', 'Key_V', '실드 셀 뱅크 사용', 'Shift+V',
        modifiers=('Key_LeftShift',), label_en='Use Shield Cell',
    ),
    PresetBindingSpec(
        'ChargeECM', 'Key_B', 'ECM 충전', 'Shift+B',
        modifiers=('Key_LeftShift',), label_en='Charge ECM',
    ),
    PresetBindingSpec(
        'TriggerScanNeutraliser', 'Key_B', '스캔 중화기 발동', 'Ctrl+B',
        modifiers=('Key_LeftControl',), label_en='Trigger Scan Neutraliser',
    ),
    # --- Maps & targeting / fire groups ---
    PresetBindingSpec(
        'GalaxyMapOpen', 'Key_Grave', '은하계 지도 열기', '`',
        context='general',
        label_en='Open Galaxy Map',
    ),
    PresetBindingSpec(
        'SystemMapOpen', 'Key_BackSlash', '성계 지도 열기', '\\',
        context='general',
        label_en='Open System Map',
    ),
    PresetBindingSpec(
        'CycleNextHostileTarget', 'Key_Comma', '다음 적대 표적 선택', ',',
        label_en='Cycle Next Hostile Target',
    ),
    PresetBindingSpec(
        'CyclePreviousHostileTarget', 'Key_Period', '이전 적대 표적 선택', '.',
        label_en='Cycle Previous Hostile Target',
    ),
    PresetBindingSpec(
        'CyclePreviousTarget', 'Key_G', '이전 함선 선택', 'Shift+G',
        modifiers=('Key_LeftShift',), label_en='Cycle Previous Ship',
    ),
    PresetBindingSpec(
        'CyclePreviousSubsystem', 'Key_Y', '이전 하위 모듈 선택', 'Shift+Y',
        modifiers=('Key_LeftShift',), label_en='Cycle Previous Subsystem',
    ),
    PresetBindingSpec(
        'CycleFireGroupPrevious', 'Key_N', '이전 화기군 선택', 'Shift+N',
        modifiers=('Key_LeftShift',), label_en='Cycle Previous Fire Group',
    ),
    PresetBindingSpec(
        'CyclePreviousPage', 'Key_Z', '이전 페이지 (보조 Insert 키 제거)', 'Z',
        clear_secondary=True,
        context='general',
        label_en='Cycle Previous Page (removes NVDA Insert secondary)',
    ),
    # --- SLF fighter orders moved off Numpad 0..6 (NVDA review cursor protection) ---
    PresetBindingSpec(
        'OrderRequestDock', 'Key_5', '함재기 도킹 요청 (Numpad 대체)', 'Ctrl+5',
        clear_secondary=True,
        modifiers=('Key_LeftControl',),
        label_en='Fighter Order: Request Dock (replaces Numpad 0)',
    ),
    PresetBindingSpec(
        'OrderDefensiveBehaviour', 'Key_6', '함재기 방어 태세 (Numpad 대체)', 'Ctrl+6',
        clear_secondary=True,
        modifiers=('Key_LeftControl',),
        label_en='Fighter Order: Defend (replaces Numpad 1)',
    ),
    PresetBindingSpec(
        'OrderAggressiveBehaviour', 'Key_7', '함재기 공격 태세 (Numpad 대체)', 'Ctrl+7',
        clear_secondary=True,
        modifiers=('Key_LeftControl',),
        label_en='Fighter Order: Engage at Will (replaces Numpad 2)',
    ),
    PresetBindingSpec(
        'OrderFocusTarget', 'Key_8', '함재기 표적 집중 공격 (Numpad 대체)', 'Ctrl+8',
        clear_secondary=True,
        modifiers=('Key_LeftControl',),
        label_en='Fighter Order: Attack Target (replaces Numpad 3)',
    ),
    PresetBindingSpec(
        'OrderHoldFire', 'Key_9', '함재기 사격 중지 (Numpad 대체)', 'Ctrl+9',
        clear_secondary=True,
        modifiers=('Key_LeftControl',),
        label_en='Fighter Order: Hold Fire (replaces Numpad 4)',
    ),
    PresetBindingSpec(
        'OrderHoldPosition', 'Key_0', '함재기 위치 사수 (Numpad 대체)', 'Ctrl+0',
        clear_secondary=True,
        modifiers=('Key_LeftControl',),
        label_en='Fighter Order: Hold Position (replaces Numpad 5)',
    ),
    PresetBindingSpec(
        'OrderFollow', 'Key_Minus', '함재기 편대 추종 (Numpad 대체)', 'Ctrl+-',
        clear_secondary=True,
        modifiers=('Key_LeftControl',),
        label_en='Fighter Order: Follow Me (replaces Numpad 6)',
    ),
    # --- Explicit UI navigation (prevents base-preset Enter/Space/Arrow gaps) ---
    PresetBindingSpec(
        'UI_Select', 'Key_Space', 'UI 선택', 'Space / Enter',
        context='general', label_en='UI Select', secondary_key='Key_Enter',
    ),
    PresetBindingSpec(
        'UI_Up', 'Key_W', 'UI 위로 이동', 'W / Up',
        context='general', label_en='UI Up', secondary_key='Key_UpArrow',
    ),
    PresetBindingSpec(
        'UI_Down', 'Key_S', 'UI 아래로 이동', 'S / Down',
        context='general', label_en='UI Down', secondary_key='Key_DownArrow',
    ),
    PresetBindingSpec(
        'UI_Left', 'Key_A', 'UI 왼쪽 이동', 'A / Left',
        context='general', label_en='UI Left', secondary_key='Key_LeftArrow',
    ),
    PresetBindingSpec(
        'UI_Right', 'Key_D', 'UI 오른쪽 이동', 'D / Right',
        context='general', label_en='UI Right', secondary_key='Key_RightArrow',
    ),
    # --- Explicit safety, Shift-modifier & NVDA unbinds ---
    PresetBindingSpec(
        'UIFocus', '', '단독 Left Shift UI 포커스 해제 (Shift 조합키 보호)', 'Unbound',
        context='general',
        unbind=True,
        label_en='Unbind bare Left Shift UI Focus (protects Shift chords)',
    ),
    PresetBindingSpec(
        'UIFocus_Buggy', '', 'SRV 단독 Left Shift UI 포커스 해제 (Shift 조합키 보호)', 'Unbound',
        context='srv',
        unbind=True,
        label_en='Unbind SRV bare Left Shift UI Focus (protects Shift chords)',
    ),
    PresetBindingSpec(
        'ShipSpotLightToggle', '', '함선 라이트 해제 (시각 전용 / NVDA Insert 충돌 제거)', 'Unbound',
        context='ship',
        unbind=True,
        label_en='Unbind Ship Lights (visual-only / removes NVDA Insert conflict)',
    ),
    PresetBindingSpec(
        'NightVisionToggle', '', '야간 투시 해제 (시각 전용)', 'Unbound',
        context='ship',
        unbind=True,
        label_en='Unbind Night Vision (visual-only)',
    ),
    PresetBindingSpec(
        'HeadlightsBuggyButton', '', 'SRV 라이트 해제 (시각 전용 / 포탑 L 충돌 제거)', 'Unbound',
        context='srv',
        unbind=True,
        label_en='Unbind SRV Headlights (visual-only / frees L for turret yaw)',
    ),
    PresetBindingSpec(
        'MicrophoneMute', '', '마이크 음소거 해제 (성계 지도 \\ 충돌 방지)', 'Unbound',
        context='general',
        unbind=True,
        label_en='Unbind Microphone Mute (avoids System Map backslash conflict)',
    ),
    PresetBindingSpec(
        'EjectAllCargo', '', '모든 화물 투하 해제 (실수 방지)', 'Unbound',
        context='ship',
        unbind=True,
        label_en='Unbind Eject All Cargo (safety guard)',
    ),
    PresetBindingSpec(
        'EjectAllCargo_Buggy', '', 'SRV 화물 전체 투하 해제 (실수 방지)', 'Unbound',
        context='srv',
        unbind=True,
        label_en='Unbind SRV Eject All Cargo (safety guard)',
    ),
    # --- General FSS / DSS mouse-only blocker fixes (IJKL camera; I looks up and K looks down) ---
    PresetBindingSpec(
        'ExplorationFSSDiscoveryScan', 'Key_Space', 'FSS 탐색 스캔 (마우스3 대체)', 'Space',
        preserve_primary_as_secondary=True,
        context='general',
        label_en='FSS Discovery Scan (replaces Mouse 3)',
    ),
    PresetBindingSpec(
        'ExplorationFSSZoomIn', 'Key_E', 'FSS 확대 (마우스1 대체)', 'E',
        preserve_primary_as_secondary=True,
        context='general',
        label_en='FSS Zoom In (replaces Mouse 1)',
    ),
    PresetBindingSpec(
        'ExplorationFSSZoomOut', 'Key_Q', 'FSS 축소 (마우스2 대체)', 'Q',
        preserve_primary_as_secondary=True,
        context='general',
        label_en='FSS Zoom Out (replaces Mouse 2)',
    ),
    # Elite Dangerous FSS pitch buttons act opposite to their tag names:
    # Decrease tilts the camera UP and Increase tilts the camera DOWN.
    PresetBindingSpec(
        'ExplorationFSSCameraPitchDecreaseButton', 'Key_I', 'FSS 카메라 위로', 'I',
        context='general',
        label_en='FSS Camera Look Up',
    ),
    PresetBindingSpec(
        'ExplorationFSSCameraPitchIncreaseButton', 'Key_K', 'FSS 카메라 아래로', 'K',
        context='general',
        label_en='FSS Camera Look Down',
    ),
    PresetBindingSpec(
        'ExplorationFSSCameraYawDecreaseButton', 'Key_J', 'FSS 카메라 왼쪽', 'J',
        context='general',
        label_en='FSS Camera Yaw Left',
    ),
    PresetBindingSpec(
        'ExplorationFSSCameraYawIncreaseButton', 'Key_L', 'FSS 카메라 오른쪽', 'L',
        context='general',
        label_en='FSS Camera Yaw Right',
    ),
    PresetBindingSpec(
        # Not Space: that fires the probes, and each shot would also turn the view.
        'ExplorationSAAChangeScannedAreaViewToggle', 'Key_V', 'DSS 스캔 면 전환 (마우스3 대체)', 'V',
        preserve_primary_as_secondary=True,
        context='general',
        label_en='DSS Toggle Front/Back View (replaces Mouse 3)',
    ),
    PresetBindingSpec(
        'SAAThirdPersonPitchUpButton', 'Key_I', 'DSS 조준 위로', 'I',
        context='general',
        label_en='DSS Aim Up',
    ),
    PresetBindingSpec(
        'SAAThirdPersonPitchDownButton', 'Key_K', 'DSS 조준 아래로', 'K',
        context='general',
        label_en='DSS Aim Down',
    ),
    PresetBindingSpec(
        'SAAThirdPersonYawLeftButton', 'Key_J', 'DSS 조준 왼쪽', 'J',
        context='general',
        label_en='DSS Aim Left',
    ),
    PresetBindingSpec(
        'SAAThirdPersonYawRightButton', 'Key_L', 'DSS 조준 오른쪽', 'L',
        context='general',
        label_en='DSS Aim Right',
    ),
    # --- Galaxy Map / System Map / Orrery 3D camera controls ---
    PresetBindingSpec(
        'CamTranslateForward', 'Key_W', '은하 지도 카메라 전진', 'W',
        context='general',
        label_en='Galaxy Map Camera Forward',
    ),
    PresetBindingSpec(
        'CamTranslateBackward', 'Key_S', '은하 지도 카메라 후진', 'S',
        context='general',
        label_en='Galaxy Map Camera Backward',
    ),
    PresetBindingSpec(
        'CamTranslateLeft', 'Key_A', '은하 지도 카메라 왼쪽 이동', 'A',
        context='general',
        label_en='Galaxy Map Camera Left',
    ),
    PresetBindingSpec(
        'CamTranslateRight', 'Key_D', '은하 지도 카메라 오른쪽 이동', 'D',
        context='general',
        label_en='Galaxy Map Camera Right',
    ),
    PresetBindingSpec(
        'CamTranslateUp', 'Key_R', '은하 지도 카메라 위로 이동', 'R',
        context='general',
        label_en='Galaxy Map Camera Up',
    ),
    PresetBindingSpec(
        'CamTranslateDown', 'Key_F', '은하 지도 카메라 아래로 이동', 'F',
        context='general',
        label_en='Galaxy Map Camera Down',
    ),
    PresetBindingSpec(
        'CamZoomIn', 'Key_Z', '은하 지도 줌 인', 'Z',
        context='general',
        label_en='Galaxy Map Zoom In',
    ),
    PresetBindingSpec(
        'CamZoomOut', 'Key_X', '은하 지도 줌 아웃', 'X',
        context='general',
        label_en='Galaxy Map Zoom Out',
    ),
    PresetBindingSpec(
        'CamYawLeft', 'Key_Q', '은하 지도 카메라 왼쪽 회전', 'Q',
        context='general',
        label_en='Galaxy Map Yaw Left',
    ),
    PresetBindingSpec(
        'CamYawRight', 'Key_E', '은하 지도 카메라 오른쪽 회전', 'E',
        context='general',
        label_en='Galaxy Map Yaw Right',
    ),
    PresetBindingSpec(
        'CamPitchUp', 'Key_T', '은하 지도 카메라 피치 위로', 'T',
        context='general',
        label_en='Galaxy Map Pitch Up',
    ),
    PresetBindingSpec(
        'CamPitchDown', 'Key_G', '은하 지도 카메라 피치 아래로', 'G',
        context='general',
        label_en='Galaxy Map Pitch Down',
    ),
    PresetBindingSpec(
        'GalaxyMapHome', 'Key_Home', '은하 지도 현재 함선 위치로 이동', 'Home',
        context='general',
        label_en='Galaxy Map Centre on Ship',
    ),
    # --- SRV ground driving, air pitch, turret & utilities (WASD drive + IJKL turret/pitch) ---
    PresetBindingSpec(
        'PhotoCameraToggle_Buggy', '', 'SRV 카메라 단축키 해제 (Space 발사 충돌 방지)', 'Unbound',
        context='srv',
        unbind=True,
        label_en='Unbind SRV Photo Camera (keeps Space clean for fire)',
    ),
    PresetBindingSpec(
        'IncreaseSpeedButtonMax', 'Key_W', 'SRV 전진 가속', 'W',
        context='srv',
        label_en='SRV Accelerate Forward',
    ),
    PresetBindingSpec(
        'DecreaseSpeedButtonMax', 'Key_S', 'SRV 감속 / 후진', 'S',
        context='srv',
        label_en='SRV Decelerate / Reverse',
    ),
    PresetBindingSpec(
        'BuggyPitchUpButton', 'Key_I', 'SRV 공중 피치 위로', 'I',
        context='srv',
        label_en='SRV Air Pitch Up',
    ),
    PresetBindingSpec(
        'BuggyPitchDownButton', 'Key_K', 'SRV 공중 피치 아래로', 'K',
        context='srv',
        label_en='SRV Air Pitch Down',
    ),
    PresetBindingSpec(
        'VerticalThrustersButton', 'Key_F', 'SRV 수직 스러스터 (Space 발사 충돌 해소)', 'F',
        clear_secondary=True,
        context='srv',
        label_en='SRV Vertical Thrusters (frees Space for primary fire)',
    ),
    PresetBindingSpec(
        'BuggyPrimaryFireButton', 'Key_Space', 'SRV 1차 발사 (마우스1 대체)', 'Space',
        preserve_primary_as_secondary=True,
        context='srv',
        label_en='SRV Primary Fire',
    ),
    PresetBindingSpec(
        'BuggySecondaryFireButton', 'Key_B', 'SRV 2차 발사 / 데이터 스캐너 (마우스2 대체)', 'B',
        preserve_primary_as_secondary=True,
        context='srv',
        label_en='SRV Secondary Fire / Data Link Scanner',
    ),
    PresetBindingSpec(
        'SelectTarget_Buggy', 'Key_T', 'SRV 표적 선택 (마우스2 대체)', 'T',
        preserve_primary_as_secondary=True,
        context='srv',
        label_en='SRV Select Target Ahead',
    ),
    PresetBindingSpec(
        'BuggyCycleFireGroupNext', 'Key_N', 'SRV 다음 화기군 선택', 'N',
        context='srv',
        label_en='SRV Cycle Next Fire Group',
    ),
    PresetBindingSpec(
        'BuggyCycleFireGroupPrevious', 'Key_N', 'SRV 이전 화기군 선택', 'Shift+N',
        context='srv',
        modifiers=('Key_LeftShift',),
        label_en='SRV Cycle Previous Fire Group',
    ),
    PresetBindingSpec(
        'PlayerHUDModeToggle_Buggy', 'Key_M', 'SRV HUD 전투/분석 모드 전환', 'Shift+M',
        context='srv',
        modifiers=('Key_LeftShift',),
        label_en='SRV Switch Cockpit Mode (Combat / Analysis)',
    ),
    PresetBindingSpec(
        'BuggyToggleReverseThrottleInput', 'Key_R', 'SRV 후진 전환', 'R',
        context='srv',
        label_en='SRV Reverse Throttle Toggle',
    ),
    PresetBindingSpec(
        'ToggleCargoScoop_Buggy', 'Key_SemiColon', 'SRV 화물 스쿠프 전개/수납', 'Shift+;',
        context='srv',
        modifiers=('Key_LeftShift',),
        label_en='SRV Toggle Cargo Scoop',
    ),
    PresetBindingSpec(
        'ToggleDriveAssist', 'Key_Z', 'SRV 드라이브 어시스트 전환', 'Shift+Z',
        context='srv',
        modifiers=('Key_LeftShift',),
        label_en='SRV Toggle Drive Assist',
    ),
    PresetBindingSpec(
        'AutoBreakBuggyButton', 'Key_X', 'SRV 수동 브레이크', 'X',
        context='srv',
        label_en='SRV Handbrake',
    ),
    PresetBindingSpec(
        'ToggleBuggyTurretButton', 'Key_U', 'SRV 포탑 모드 전환', 'Ctrl+U',
        context='srv',
        modifiers=('Key_LeftControl',),
        label_en='SRV Toggle Turret Mode',
    ),
    PresetBindingSpec(
        'RecallDismissShip', 'Key_H', 'SRV 함선 호출 / 귀환', 'Ctrl+H',
        context='srv',
        modifiers=('Key_LeftControl',),
        label_en='SRV Recall / Dismiss Ship',
    ),
    PresetBindingSpec(
        'GalaxyMapOpen_Buggy', 'Key_Grave', 'SRV 은하계 지도 열기', '`',
        context='srv',
        label_en='SRV Open Galaxy Map',
    ),
    PresetBindingSpec(
        'SystemMapOpen_Buggy', 'Key_BackSlash', 'SRV 성계 지도 열기', '\\',
        context='srv',
        label_en='SRV Open System Map',
    ),
    PresetBindingSpec(
        'BuggyTurretPitchUpButton', 'Key_I', 'SRV 포탑 위로', 'I',
        context='srv',
        label_en='SRV Turret Pitch Up',
    ),
    PresetBindingSpec(
        'BuggyTurretPitchDownButton', 'Key_K', 'SRV 포탑 아래로', 'K',
        context='srv',
        label_en='SRV Turret Pitch Down',
    ),
    PresetBindingSpec(
        'BuggyTurretYawLeftButton', 'Key_J', 'SRV 포탑 왼쪽', 'J',
        context='srv',
        label_en='SRV Turret Yaw Left',
    ),
    PresetBindingSpec(
        'BuggyTurretYawRightButton', 'Key_L', 'SRV 포탑 오른쪽', 'L',
        context='srv',
        label_en='SRV Turret Yaw Right',
    ),
) + build_onfoot_preset_specs(PresetBindingSpec)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_bytes(data)
    tmp.replace(path)


def _resolve_base_binds_file(directory: Path, install_root: Path | None) -> Path:
    current = read_bindings(directory=directory, install_root=install_root)
    if current.get('confirmed'):
        ship_preset = current.get('preset_by_context', {}).get('ship')
        for item in current.get('files', ()):
            if item.get('preset') == ship_preset:
                candidate = Path(item['path'])
                if candidate.is_file() and candidate.stem.split('.')[0] != PRESET_NAME:
                    return candidate
    if install_root is None:
        install_root = Path(discover_install()['install_root'])
    default = install_root / 'Products' / 'elite-dangerous-odyssey-64' / 'ControlSchemes' / 'KeyboardMouseOnly.binds'
    if not default.is_file():
        raise FileNotFoundError(
            i18n.t(
                '기본 프리셋 파일을 찾지 못했습니다: {path}',
                'Base preset file not found: {path}',
                path=default,
            ),
        )
    return default


def _set_value_element(root: ET.Element, tag: str, value: str) -> None:
    el = root.find(tag)
    if el is None:
        el = ET.SubElement(root, tag)
    el.set('Value', value)


def _set_keyboard_binding(root: ET.Element, spec: PresetBindingSpec) -> None:
    action_el = root.find(spec.action)
    if action_el is None:
        action_el = ET.SubElement(root, spec.action)
    primary = action_el.find('Primary')
    prev_primary_dev = primary.get('Device', '') if primary is not None else ''
    prev_primary_key = primary.get('Key', '') if primary is not None else ''
    prev_primary_mods = (
        tuple(m.get('Key', '') for m in primary.findall('Modifier') if m.get('Device') == 'Keyboard')
        if primary is not None
        else ()
    )
    if primary is None:
        primary = ET.SubElement(action_el, 'Primary')
    else:
        primary.clear()

    if spec.unbind:
        primary.set('Device', '{NoDevice}')
        primary.set('Key', '')
        secondary = action_el.find('Secondary')
        if secondary is None:
            secondary = ET.SubElement(action_el, 'Secondary')
        else:
            secondary.clear()
        secondary.set('Device', '{NoDevice}')
        secondary.set('Key', '')
        return

    primary.set('Device', 'Keyboard')
    primary.set('Key', spec.key)
    for mod in spec.modifiers:
        mod_el = ET.SubElement(primary, 'Modifier')
        mod_el.set('Device', 'Keyboard')
        mod_el.set('Key', mod)

    secondary = action_el.find('Secondary')
    if secondary is None:
        secondary = ET.SubElement(action_el, 'Secondary')
        secondary.set('Device', '{NoDevice}')
        secondary.set('Key', '')
    elif spec.clear_secondary:
        secondary.clear()
        secondary.set('Device', '{NoDevice}')
        secondary.set('Key', '')
    if (
        spec.secondary_key
        and secondary.get('Device', '') in ('', '{NoDevice}', 'Keyboard')
    ):
        secondary.clear()
        secondary.set('Device', 'Keyboard')
        secondary.set('Key', spec.secondary_key)
    if (
        spec.preserve_primary_as_secondary
        and prev_primary_dev
        and prev_primary_dev != '{NoDevice}'
        and prev_primary_key
        and not (prev_primary_dev == 'Keyboard' and prev_primary_key == spec.key and prev_primary_mods == spec.modifiers)
        and (not secondary.get('Key') or secondary.get('Device') in ('', '{NoDevice}'))
    ):
        secondary.clear()
        secondary.set('Device', prev_primary_dev)
        secondary.set('Key', prev_primary_key)


def _read_selector_slots(selector: Path) -> list[str]:
    if not selector.is_file():
        return ['KeyboardMouseOnly'] * 4
    lines = [line.strip() for line in selector.read_bytes().decode('utf-8-sig').splitlines()]
    while lines and not lines[-1]:
        lines.pop()
    if len(lines) == 1:
        return [lines[0]] * 4
    if len(lines) == 4 and all(lines):
        return lines
    return ['KeyboardMouseOnly'] * 4


def _summary_bindings() -> list[dict]:
    return [
        {
            'action': s.action,
            'key': s.key,
            'display_key': s.display_key,
            'label': i18n.pick(s.label_kr, s.label_en or s.label_kr),
            'context': s.context,
            'modifiers': list(s.modifiers),
            'unbind': s.unbind,
        }
        for s in KEYBOARD_PRESET_SPECS
    ]


def keyboard_preset_status(*, directory: Path | None = None, install_root: Path | None = None) -> dict:
    directory = directory or bindings_directory()
    if install_root is None:
        try:
            install_root = Path(discover_install()['install_root'])
        except Exception:
            install_root = None
    selector = directory / 'StartPreset.4.start'
    backup = directory / BACKUP_FILENAME
    preset_path = directory / PRESET_FILENAME
    bindings = read_bindings(directory=directory, install_root=install_root)
    by_context = bindings.get('preset_by_context', {})
    ship_preset = by_context.get('ship')
    active = (
        bindings.get('confirmed') is True
        and all(by_context.get(ctx) == PRESET_NAME for ctx in MANAGED_CONTEXTS)
    )
    return {
        'preset_name': PRESET_NAME,
        'installed': preset_path.is_file(),
        'active': active,
        'all_managed_active': active,
        'managed_contexts': list(MANAGED_CONTEXTS),
        'confirmed': bool(bindings.get('confirmed')),
        'ship_preset': ship_preset,
        'preset_by_context': by_context,
        'preset_path': str(preset_path),
        'selector_path': str(selector),
        'backup_exists': backup.is_file(),
        'bindings': _summary_bindings(),
    }


def _own_preset_files(directory: Path) -> list[Path]:
    """The preset's files, with the current generation first and then the newest older one."""
    pattern = re.compile(re.escape(PRESET_NAME) + r'\.4\.(\d+)\.binds')
    found = [(match, path) for path in directory.glob(f'{PRESET_NAME}.4.*.binds')
             if (match := pattern.fullmatch(path.name))]
    found.sort(key=lambda item: (item[1].name == PRESET_FILENAME, int(item[0].group(1))), reverse=True)
    return [path for _match, path in found]


def _controllers_from_own_preset(files: list[Path]) -> ControllerInputs:
    for path in files:
        try:
            inputs = collect_controller_inputs(ET.fromstring(path.read_bytes().decode('utf-8-sig')))
        except (ET.ParseError, UnicodeDecodeError):
            continue  # A damaged file has nothing to carry over; it is still backed up.
        if inputs:
            return inputs
    return ControllerInputs()


def _backup_preset_file(path: Path) -> Path:
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    target = path.with_name(f'{path.name}.before-apply-{stamp}.bak')
    number = 2
    while target.exists():
        target = path.with_name(f'{path.name}.before-apply-{stamp}-{number}.bak')
        number += 1
    _atomic_write_bytes(target, path.read_bytes())
    return target


def _action_label(action: str) -> str:
    for spec in KEYBOARD_PRESET_SPECS:
        if spec.action == action:
            return i18n.pick(spec.label_kr, spec.label_en or spec.label_kr)
    return action


def apply_keyboard_preset(*, directory: Path | None = None, install_root: Path | None = None) -> dict:
    """Create EliteAccessKeyboard.4.2.binds and activate it for general/ship/srv/on_foot contexts with backup."""
    directory = directory or bindings_directory()
    if install_root is None:
        install_root = Path(discover_install()['install_root'])
    directory.mkdir(parents=True, exist_ok=True)

    base_file = _resolve_base_binds_file(directory, install_root)
    raw_xml = base_file.read_bytes().decode('utf-8-sig')
    root = ET.fromstring(raw_xml)
    root.set('PresetName', PRESET_NAME)
    root.set('MajorVersion', PRESET_MAJOR)
    root.set('MinorVersion', PRESET_MINOR)
    if 'SortOrder' not in root.attrib:
        root.set('SortOrder', '0')

    # The layout in use wins. The stock layout has no controller, so then take the inputs
    # from the preset file that is about to be replaced.
    own_files = _own_preset_files(directory)
    controllers = collect_controller_inputs(root)
    controllers_in_base = bool(controllers)
    if not controllers:
        controllers = _controllers_from_own_preset(own_files)

    for spec in KEYBOARD_PRESET_SPECS:
        _set_keyboard_binding(root, spec)
    # Disable mouse flight / FSS / DSS / SRV / turret axes so cursor position or
    # accidental trackpad touch never causes continuous virtual-joystick drift.
    for axis_tag in MOUSE_DRIFT_AXIS_TAGS:
        _set_value_element(root, axis_tag, '')
    for sens_tag, sens_val in ONFOOT_HUMANOID_SENSITIVITY_VALUES:
        _set_value_element(root, sens_tag, sens_val)
    lost = restore_controller_inputs(
        root, controllers,
        preset_actions={spec.action for spec in KEYBOARD_PRESET_SPECS},
        already_in_root=controllers_in_base,
    )

    xml_bytes = b'\xef\xbb\xbf<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding='utf-8')
    preset_path = directory / PRESET_FILENAME
    backups = [_backup_preset_file(old) for old in own_files if old.read_bytes() != xml_bytes]
    # Remove any older EliteAccessKeyboard.4.*.binds so read_bindings sees exactly one generation.
    for old in own_files:
        if old != preset_path:
            old.unlink()
    _atomic_write_bytes(preset_path, xml_bytes)

    selector = directory / 'StartPreset.4.start'
    backup = directory / BACKUP_FILENAME
    if selector.is_file() and not backup.is_file():
        _atomic_write_bytes(backup, selector.read_bytes())

    slots = _read_selector_slots(selector)
    for idx in _MANAGED_SLOT_INDICES:
        slots[idx] = PRESET_NAME  # general (0), ship (1), srv (2), on_foot (3)
    selector_text = '\n'.join(slots) + '\n'
    _atomic_write_bytes(selector, selector_text.encode('utf-8'))

    verified = read_bindings(directory=directory, install_root=install_root)
    by_context = verified.get('preset_by_context', {})
    if not verified.get('confirmed') or any(by_context.get(ctx) != PRESET_NAME for ctx in MANAGED_CONTEXTS):
        raise RuntimeError(
            i18n.t(
                '프리셋 적용 후 바인딩 검증에 실패했습니다: {detail}',
                'Binding verification failed after applying preset: {detail}',
                detail=verified.get('errors') or verified.get('reason') or by_context,
            ),
        )

    st = keyboard_preset_status(directory=directory, install_root=install_root)
    st['applied'] = True
    st['base_file'] = str(base_file)
    st['controller_actions_kept'] = len(controllers.actions)
    st['controller_buttons_replaced'] = [_action_label(action) for action in lost]
    st['preset_file_backups'] = [str(path) for path in backups]
    st['restart_note'] = i18n.pick(
        '게임이 이미 실행 중이면 재시작하거나 설정에서 EliteAccessKeyboard 프리셋을 선택하면 적용됩니다.',
        'If the game is already running, restart it or select the EliteAccessKeyboard preset in Options to apply.',
    )
    return st


def restore_keyboard_preset(*, directory: Path | None = None, install_root: Path | None = None,
                            remove_preset_file: bool = False) -> dict:
    """Restore StartPreset.4.start from backup (or fall back to KeyboardMouseOnly)."""
    directory = directory or bindings_directory()
    if install_root is None:
        try:
            install_root = Path(discover_install()['install_root'])
        except Exception:
            install_root = None
    selector = directory / 'StartPreset.4.start'
    backup = directory / BACKUP_FILENAME
    if backup.is_file():
        _atomic_write_bytes(selector, backup.read_bytes())
        backup.unlink()
        source = 'backup'
    else:
        slots = _read_selector_slots(selector)
        slots = ['KeyboardMouseOnly' if s == PRESET_NAME else s for s in slots]
        _atomic_write_bytes(selector, ('\n'.join(slots) + '\n').encode('utf-8'))
        source = 'default_fallback'

    if remove_preset_file:
        for old in directory.glob(f'{PRESET_NAME}.4.*.binds'):
            old.unlink(missing_ok=True)

    st = keyboard_preset_status(directory=directory, install_root=install_root)
    st['restored'] = True
    st['restored_from'] = source
    return st
