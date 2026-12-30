"""Odyssey on-foot keyboard-only binding specs appended to ``KEYBOARD_PRESET_SPECS``."""
from __future__ import annotations


def build_onfoot_preset_specs(spec_cls):
    """Return Odyssey on-foot keyboard-only specs using ``PresetBindingSpec``."""
    return (
        # --- Odyssey On-Foot keyboard-only controls (arrow look, '/' & Left Alt freed) ---
        spec_cls(
            'HumanoidRotateLeftButton', 'Key_LeftArrow', '도보 왼쪽 회전', 'Left Arrow',
            clear_secondary=True,
            context='on_foot',
            label_en='On-Foot Turn Left',
        ),
        spec_cls(
            'HumanoidRotateRightButton', 'Key_RightArrow', '도보 오른쪽 회전', 'Right Arrow',
            clear_secondary=True,
            context='on_foot',
            label_en='On-Foot Turn Right',
        ),
        spec_cls(
            'HumanoidPitchUpButton', 'Key_UpArrow', '도보 시선 위로', 'Up Arrow',
            clear_secondary=True,
            context='on_foot',
            label_en='On-Foot Look Up',
        ),
        spec_cls(
            'HumanoidPitchDownButton', 'Key_DownArrow', '도보 시선 아래로', 'Down Arrow',
            clear_secondary=True,
            context='on_foot',
            label_en='On-Foot Look Down',
        ),
        spec_cls(
            'HumanoidWalkButton', 'Key_Z', '도보 걷기 전환 (/ 대시보드 충돌 해제)', 'Z',
            clear_secondary=True,
            context='on_foot',
            label_en='On-Foot Walk Toggle (frees / for dashboard)',
        ),
        spec_cls(
            'HumanoidItemWheelButton', 'Key_I', '도보 아이템 휠 (Left Alt 충돌 해제)', 'I',
            clear_secondary=True,
            context='on_foot',
            label_en='On-Foot Item Wheel (frees Left Alt hotkeys)',
        ),
        spec_cls(
            'HumanoidItemWheelButton_XLeft', 'Key_A', '도보 아이템 휠 왼쪽', 'A',
            clear_secondary=True,
            context='on_foot',
            label_en='On-Foot Item Wheel Left',
        ),
        spec_cls(
            'HumanoidItemWheelButton_XRight', 'Key_D', '도보 아이템 휠 오른쪽', 'D',
            clear_secondary=True,
            context='on_foot',
            label_en='On-Foot Item Wheel Right',
        ),
        spec_cls(
            'HumanoidItemWheelButton_YUp', 'Key_W', '도보 아이템 휠 위', 'W',
            clear_secondary=True,
            context='on_foot',
            label_en='On-Foot Item Wheel Up',
        ),
        spec_cls(
            'HumanoidItemWheelButton_YDown', 'Key_S', '도보 아이템 휠 아래', 'S',
            clear_secondary=True,
            context='on_foot',
            label_en='On-Foot Item Wheel Down',
        ),
        spec_cls(
            'HumanoidPrimaryFireButton', 'Key_RightControl', '도보 도구/무기 사용 (마우스1 대체)', 'Right Ctrl',
            preserve_primary_as_secondary=True,
            context='on_foot',
            label_en='On-Foot Primary Fire / Use Tool',
        ),
        spec_cls(
            'HumanoidZoomButton', 'Key_O', '도보 조준 / 줌 (마우스2 대체)', 'O',
            preserve_primary_as_secondary=True,
            context='on_foot',
            label_en='On-Foot Aim / Zoom',
        ),
        # Clear stock secondary arrow bindings so arrow-key camera turning never fires suit modules.
        spec_cls(
            'HumanoidToggleShieldBoosterModuleButton', 'Key_4', '도보 실드 부스터 (보조 화살표 해제)', '4',
            clear_secondary=True,
            context='on_foot',
            label_en='On-Foot Shield Booster (clears Left Arrow secondary)',
        ),
        spec_cls(
            'HumanoidToggleJumpAssistModuleButton', 'Key_5', '도보 점프 보조 (보조 화살표 해제)', '5',
            clear_secondary=True,
            context='on_foot',
            label_en='On-Foot Jump Assist (clears Up Arrow secondary)',
        ),
        spec_cls(
            'HumanoidToggleWeaponBoosterModuleButton', 'Key_6', '도보 무기 부스터 (보조 화살표 해제)', '6',
            clear_secondary=True,
            context='on_foot',
            label_en='On-Foot Weapon Booster (clears Right Arrow secondary)',
        ),
        spec_cls(
            'HumanoidPulseScanButton', 'Key_B', '도보 펄스 스캔 (보조 화살표 해제)', 'B',
            clear_secondary=True,
            context='on_foot',
            label_en='On-Foot Pulse Scan (clears Down Arrow secondary)',
        ),
    )
