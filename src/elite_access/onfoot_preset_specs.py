"""Odyssey on-foot keyboard-only binding specs, sensitivity defaults, and VK resolvers."""
from __future__ import annotations

import math
from typing import Any

ONFOOT_HUMANOID_SENSITIVITY_VALUES: tuple[tuple[str, str], ...] = (
    ('HumanoidRotateSensitivity', '0.30'),
    ('HumanoidPitchSensitivity', '0.25'),
)

DEFAULT_ONFOOT_TURN_KEYS: dict[str, str] = {
    'yaw_left': 'Key_LeftArrow',
    'yaw_right': 'Key_RightArrow',
    'pitch_up': 'Key_UpArrow',
    'pitch_down': 'Key_DownArrow',
}
DEFAULT_ONFOOT_YAW_KEYS: dict[str, str] = {
    'yaw_left': 'Key_LeftArrow',
    'yaw_right': 'Key_RightArrow',
}
_ONFOOT_TURN_ACTION_MAP: dict[str, str] = {
    'yaw_left': 'HumanoidRotateLeftButton',
    'yaw_right': 'HumanoidRotateRightButton',
    'pitch_up': 'HumanoidPitchUpButton',
    'pitch_down': 'HumanoidPitchDownButton',
}

_KEY_TO_VK: dict[str, int] = {
    'Key_Up': 0x26, 'Key_UpArrow': 0x26,
    'Key_Down': 0x28, 'Key_DownArrow': 0x28,
    'Key_Left': 0x25, 'Key_LeftArrow': 0x25,
    'Key_Right': 0x27, 'Key_RightArrow': 0x27,
    'Key_Space': 0x20,
    'Key_LeftShift': 0xA0, 'Key_RightShift': 0xA1,
}
for _ch in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ':
    _KEY_TO_VK[f'Key_{_ch}'] = ord(_ch)
for _d in '0123456789':
    _KEY_TO_VK[f'Key_{_d}'] = ord(_d)


def resolve_onfoot_turn_keys(bindings: dict | None) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Resolve verified on-foot yaw/pitch keyboard bindings, falling back to Arrow keys."""
    resolved: dict[str, tuple[str, tuple[str, ...]]] = {
        k: (v, ()) for k, v in DEFAULT_ONFOOT_TURN_KEYS.items()
    }
    if not isinstance(bindings, dict):
        return resolved
    if 'confirmed' in bindings and not bindings.get('confirmed'):
        return resolved
    by_ctx = bindings.get('actions_by_context')
    onfoot_actions = by_ctx.get('on_foot') if isinstance(by_ctx, dict) else None
    actions = onfoot_actions if isinstance(onfoot_actions, dict) else bindings.get('actions')
    if not isinstance(actions, dict):
        return resolved
    for axis, action_name in _ONFOOT_TURN_ACTION_MAP.items():
        candidates = actions.get(action_name)
        if not isinstance(candidates, list):
            continue
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            dev = cand.get('device')
            key = cand.get('key')
            if dev in (None, 'Keyboard') and isinstance(key, str) and key.strip() and key != '{NoDevice}':
                mods = tuple(m for m in (cand.get('modifiers') or ()) if isinstance(m, str) and m)
                resolved[axis] = (key, mods)
                break
    return resolved


def resolve_onfoot_yaw_keys(bindings: dict | None) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Resolve verified on-foot yaw keyboard bindings, falling back to Left/RightArrow."""
    full = resolve_onfoot_turn_keys(bindings)
    return {'yaw_left': full['yaw_left'], 'yaw_right': full['yaw_right']}


def resolve_onfoot_turn_vk_map(bindings: dict | None) -> dict[int, str]:
    """Map modifier-free verified on-foot yaw/pitch VKs to axes (excluding walk keys)."""
    turn_keys = resolve_onfoot_turn_keys(bindings)
    walk_conflict_vks: set[int] = set()
    if isinstance(bindings, dict) and bindings.get('confirmed', True):
        by_ctx = bindings.get('actions_by_context')
        onfoot_actions = by_ctx.get('on_foot') if isinstance(by_ctx, dict) else None
        actions = onfoot_actions if isinstance(onfoot_actions, dict) else bindings.get('actions')
        if isinstance(actions, dict):
            for move_act in (
                'HumanoidForwardButton', 'HumanoidBackwardButton',
                'HumanoidStrafeLeftButton', 'HumanoidStrafeRightButton',
            ):
                for cand in (actions.get(move_act) or ()):
                    if isinstance(cand, dict) and not (cand.get('modifiers') or ()):
                        key = cand.get('key')
                        if isinstance(key, str) and key in _KEY_TO_VK:
                            walk_conflict_vks.add(_KEY_TO_VK[key])
                            break
    vk_map: dict[int, str] = {}
    for axis, (key, mods) in turn_keys.items():
        if mods:
            continue
        vk = _KEY_TO_VK.get(key)
        if vk is not None and vk not in walk_conflict_vks:
            vk_map[vk] = axis
    return vk_map


def resolve_onfoot_walk_vks(bindings: dict | None) -> frozenset[int]:
    """Resolve VK codes for forward walk + sprint so holding W never blocks steering yield checks."""
    turn_keys = resolve_onfoot_turn_keys(bindings)
    excluded_vks = {_KEY_TO_VK[key] for key, _mods in turn_keys.values() if key in _KEY_TO_VK}
    walk_vks: set[int] = {0x10, 0xA0, 0xA1}
    found_fwd = False
    if isinstance(bindings, dict) and bindings.get('confirmed', True):
        by_ctx = bindings.get('actions_by_context')
        onfoot_actions = by_ctx.get('on_foot') if isinstance(by_ctx, dict) else None
        actions = onfoot_actions if isinstance(onfoot_actions, dict) else bindings.get('actions')
        if isinstance(actions, dict):
            for action_name in ('HumanoidForwardButton', 'HumanoidSprintButton'):
                for cand in (actions.get(action_name) or ()):
                    if not isinstance(cand, dict):
                        continue
                    key = cand.get('key')
                    mods = cand.get('modifiers') or ()
                    if not mods and isinstance(key, str) and key in _KEY_TO_VK:
                        vk = _KEY_TO_VK[key]
                        if vk not in excluded_vks:
                            walk_vks.add(vk)
                            if action_name == 'HumanoidForwardButton':
                                found_fwd = True
                        break
    if not found_fwd and 0x57 not in excluded_vks:
        walk_vks.add(0x57)
    return frozenset(walk_vks - excluded_vks)


def resolve_onfoot_move_vks(bindings: dict | None) -> frozenset[int]:
    """Resolve unmodified keyboard VKs for on-foot W/A/S/D movement."""
    turn_keys = resolve_onfoot_turn_keys(bindings)
    excluded_vks = {_KEY_TO_VK[key] for key, _mods in turn_keys.values() if key in _KEY_TO_VK}
    defaults = {
        'HumanoidForwardButton': ord('W'),
        'HumanoidBackwardButton': ord('S'),
        'HumanoidStrafeLeftButton': ord('A'),
        'HumanoidStrafeRightButton': ord('D'),
    }
    move_vks: set[int] = set()
    actions = None
    if isinstance(bindings, dict) and bindings.get('confirmed', True):
        by_ctx = bindings.get('actions_by_context')
        onfoot_actions = by_ctx.get('on_foot') if isinstance(by_ctx, dict) else None
        cand_actions = onfoot_actions if isinstance(onfoot_actions, dict) else bindings.get('actions')
        if isinstance(cand_actions, dict):
            actions = cand_actions
    for action_name, default_vk in defaults.items():
        found = False
        if actions is not None:
            for cand in (actions.get(action_name) or ()):
                if isinstance(cand, dict) and not (cand.get('modifiers') or ()):
                    key = cand.get('key')
                    if isinstance(key, str) and key in _KEY_TO_VK:
                        vk = _KEY_TO_VK[key]
                        if vk not in excluded_vks:
                            move_vks.add(vk)
                            found = True
                        break
        if not found and default_vk not in excluded_vks:
            move_vks.add(default_vk)
    return frozenset(move_vks)


def resolve_onfoot_repeat_vks(bindings: dict | None) -> frozenset[int]:
    """Resolve unmodified VKs for on-foot WASD + look arrows whose 30 Hz OS repeats are filtered."""
    return resolve_onfoot_move_vks(bindings) | frozenset(resolve_onfoot_turn_vk_map(bindings).keys())


ONFOOT_CAPTURE_CONE_DEG = 38.0
ONFOOT_SETTLE_DEADZONE_DEG = 3.2
ONFOOT_PULSE_MIN_S = 0.065
ONFOOT_PULSE_MAX_S = 0.180
ONFOOT_PULSE_SETTLE_S = 0.110
ONFOOT_HUMAN_IDLE_DELAY_S = 0.16
ONFOOT_FRESH_TARGET_MAX_AGE_S = 0.55
ONFOOT_STALL_LIMIT = 4
ONFOOT_STALL_BACKOFF_S = 2.0
ONFOOT_STALL_MIN_CAM_DYAW_DEG = 0.8

DAMPER_TARGET_YAW_DPS = 45.0
DAMPER_TARGET_LOW_DPS = 35.0
DAMPER_TARGET_HIGH_DPS = 55.0
DAMPER_PULSE_YAW_S = 0.075
DAMPER_PULSE_PITCH_S = 0.065
DAMPER_GAP_S = 0.055
DAMPER_HOLD_INIT_YAW_S = 0.105
DAMPER_HOLD_INIT_PITCH_S = 0.090
DAMPER_HOLD_MIN_YAW_S = 0.045
DAMPER_HOLD_MAX_YAW_S = 0.220
DAMPER_HOLD_MIN_GAP_S = 0.025
DAMPER_HOLD_MAX_GAP_S = 0.085


def _norm_az(az_deg: float) -> float:
    return ((float(az_deg) + 180.0) % 360.0) - 180.0


def compute_pose_yaw_deg(pose: Any | None) -> float | None:
    """Compute continuous horizontal yaw angle [0..360) directly from live 3D ``(forward, up)``."""
    if pose is None:
        return None
    fwd, up = getattr(pose, 'forward', None), getattr(pose, 'up', None)
    if fwd is None or up is None or len(fwd) < 3 or len(up) < 3:
        raw_h = getattr(pose, 'heading_deg', None)
        return float(raw_h) % 360.0 if isinstance(raw_h, (int, float)) and math.isfinite(raw_h) else None
    ux, uy, uz = float(up[0]), float(up[1]), float(up[2])
    um = math.sqrt(ux * ux + uy * uy + uz * uz)
    if um < 0.5:
        return None
    ux, uy, uz = ux / um, uy / um, uz / um
    ax, ay, az = (1.0, 0.0, 0.0) if abs(uz) > 0.9 else (0.0, 0.0, 1.0)
    da = ax * ux + ay * uy + az * uz
    nx, ny, nz = ax - da * ux, ay - da * uy, az - da * uz
    nm = math.sqrt(nx * nx + ny * ny + nz * nz)
    if nm < 1e-4:
        return None
    nx, ny, nz = nx / nm, ny / nm, nz / nm
    ex, ey, ez = uy * nz - uz * ny, uz * nx - ux * nz, ux * ny - uy * nx
    fx, fy, fz = float(fwd[0]), float(fwd[1]), float(fwd[2])
    fn, fe = fx * nx + fy * ny + fz * nz, fx * ex + fy * ey + fz * ez
    return math.degrees(math.atan2(fe, fn)) % 360.0 if math.hypot(fe, fn) >= 1e-4 else None


def compute_damper_pulse_timing(
    axis: str,
    hold_streak: int,
    *,
    tuned_yaw_pulse_s: float = DAMPER_HOLD_INIT_YAW_S,
    tuned_yaw_gap_s: float = DAMPER_GAP_S,
) -> tuple[float, float]:
    """Return constant-speed ``(pulse_on_s, post_gap_s)`` for tap vs governed hold."""
    is_yaw = axis.startswith('yaw_')
    if max(0, int(hold_streak)) == 0:
        return (DAMPER_PULSE_YAW_S if is_yaw else DAMPER_PULSE_PITCH_S), tuned_yaw_gap_s
    if is_yaw:
        p = max(DAMPER_HOLD_MIN_YAW_S, min(DAMPER_HOLD_MAX_YAW_S, float(tuned_yaw_pulse_s)))
        g = max(DAMPER_HOLD_MIN_GAP_S, min(DAMPER_HOLD_MAX_GAP_S, float(tuned_yaw_gap_s)))
        return round(p, 4), round(g, 4)
    return DAMPER_HOLD_INIT_PITCH_S, DAMPER_GAP_S


def compute_onfoot_align_pulse(
    az_deg: float,
    *,
    capture_cone_deg: float = ONFOOT_CAPTURE_CONE_DEG,
    settle_deadzone_deg: float = ONFOOT_SETTLE_DEADZONE_DEG,
) -> tuple[str, float] | None:
    """Decide one conservative proportional yaw pulse ``(axis, seconds)`` or ``None``."""
    az = _norm_az(az_deg)
    abs_az = abs(az)
    if abs_az <= settle_deadzone_deg or abs_az > capture_cone_deg:
        return None
    axis = 'yaw_right' if az > 0.0 else 'yaw_left'
    dur = max(ONFOOT_PULSE_MIN_S, min(ONFOOT_PULSE_MAX_S, 0.060 + abs_az * 0.0038))
    return axis, round(dur, 4)


def build_onfoot_preset_specs(spec_cls):
    """Return Odyssey on-foot keyboard-only specs using ``PresetBindingSpec``."""
    return (
        spec_cls(
            'HumanoidRotateLeftButton', 'Key_LeftArrow', '도보 왼쪽 회전', 'Left Arrow',
            clear_secondary=True, context='on_foot', label_en='On-Foot Turn Left',
        ),
        spec_cls(
            'HumanoidRotateRightButton', 'Key_RightArrow', '도보 오른쪽 회전', 'Right Arrow',
            clear_secondary=True, context='on_foot', label_en='On-Foot Turn Right',
        ),
        spec_cls(
            'HumanoidPitchUpButton', 'Key_UpArrow', '도보 시선 위로', 'Up Arrow',
            clear_secondary=True, context='on_foot', label_en='On-Foot Look Up',
        ),
        spec_cls(
            'HumanoidPitchDownButton', 'Key_DownArrow', '도보 시선 아래로', 'Down Arrow',
            clear_secondary=True, context='on_foot', label_en='On-Foot Look Down',
        ),
        spec_cls(
            'HumanoidWalkButton', 'Key_Z', '도보 걷기 전환 (/ 대시보드 충돌 해제)', 'Z',
            clear_secondary=True, context='on_foot',
            label_en='On-Foot Walk Toggle (frees / for dashboard)',
        ),
        spec_cls(
            'HumanoidItemWheelButton', 'Key_I', '도보 아이템 휠 (Left Alt 충돌 해제)', 'I',
            clear_secondary=True, context='on_foot',
            label_en='On-Foot Item Wheel (frees Left Alt hotkeys)',
        ),
        spec_cls(
            'HumanoidItemWheelButton_XLeft', 'Key_A', '도보 아이템 휠 왼쪽', 'A',
            clear_secondary=True, context='on_foot', label_en='On-Foot Item Wheel Left',
        ),
        spec_cls(
            'HumanoidItemWheelButton_XRight', 'Key_D', '도보 아이템 휠 오른쪽', 'D',
            clear_secondary=True, context='on_foot', label_en='On-Foot Item Wheel Right',
        ),
        spec_cls(
            'HumanoidItemWheelButton_YUp', 'Key_W', '도보 아이템 휠 위', 'W',
            clear_secondary=True, context='on_foot', label_en='On-Foot Item Wheel Up',
        ),
        spec_cls(
            'HumanoidItemWheelButton_YDown', 'Key_S', '도보 아이템 휠 아래', 'S',
            clear_secondary=True, context='on_foot', label_en='On-Foot Item Wheel Down',
        ),
        spec_cls(
            'HumanoidPrimaryFireButton', 'Key_RightControl', '도보 도구/무기 사용 (마우스1 대체)', 'Right Ctrl',
            preserve_primary_as_secondary=True, context='on_foot',
            label_en='On-Foot Primary Fire / Use Tool',
        ),
        spec_cls(
            'HumanoidZoomButton', 'Key_O', '도보 조준 / 줌 (마우스2 대체)', 'O',
            preserve_primary_as_secondary=True, context='on_foot',
            label_en='On-Foot Aim / Zoom',
        ),
        spec_cls(
            'HumanoidToggleShieldBoosterModuleButton', 'Key_4', '도보 실드 부스터 (보조 화살표 해제)', '4',
            clear_secondary=True, context='on_foot',
            label_en='On-Foot Shield Booster (clears Left Arrow secondary)',
        ),
        spec_cls(
            'HumanoidToggleJumpAssistModuleButton', 'Key_5', '도보 점프 보조 (보조 화살표 해제)', '5',
            clear_secondary=True, context='on_foot',
            label_en='On-Foot Jump Assist (clears Up Arrow secondary)',
        ),
        spec_cls(
            'HumanoidToggleWeaponBoosterModuleButton', 'Key_6', '도보 무기 부스터 (보조 화살표 해제)', '6',
            clear_secondary=True, context='on_foot',
            label_en='On-Foot Weapon Booster (clears Right Arrow secondary)',
        ),
        spec_cls(
            'HumanoidPulseScanButton', 'Key_B', '도보 펄스 스캔 (보조 화살표 해제)', 'B',
            clear_secondary=True, context='on_foot',
            label_en='On-Foot Pulse Scan (clears Down Arrow secondary)',
        ),
    )
