"""'/' modal dashboard items and action handlers for the 4-axis CelestialSafetyGuard settings."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable

from .i18n import pick, t

_CELESTIAL_GUARD_LABELS: dict[str, tuple[str, str]] = {
    'off': ('끄기 (off)', 'Off'),
    'alert_only': ('경고만 (alert_only)', 'Alerts Only'),
    'balanced': ('균형 (balanced, 기본값)', 'Balanced (Default)'),
    'assisted': ('적극 보조 (assisted)', 'Assisted'),
}

_POST_JUMP_LABELS: dict[str, tuple[str, str]] = {
    'off': ('끄기 (off)', 'Off'),
    'dethrottle_only': ('자동 감속만 (dethrottle_only, 기본값)', 'Dethrottle Only (Default)'),
    'dethrottle_and_turn': ('감속 및 회피 선회 (dethrottle_and_turn)', 'Dethrottle & Turn'),
}

_DETOUR_POLICY_LABELS: dict[str, tuple[str, str]] = {
    'never': ('우회 안 함 (never)', 'Never Detour'),
    'emergency_only': ('비상 시만 (emergency_only)', 'Emergency Only'),
    'auto': ('자동 (auto, 기본값)', 'Auto (Default)'),
}

_AUDIO_MODE_LABELS: dict[str, tuple[str, str]] = {
    'off': ('끄기 (off)', 'Off'),
    'emergency_only': ('비상 시만 (emergency_only)', 'Emergency Only'),
    'auto': ('자동 (auto, 기본값)', 'Auto (Default)'),
}

_SAFETY_AXIS_SPECS: tuple[tuple[str, str, str, str, str, dict[str, tuple[str, str]], str], ...] = (
    (
        'ctrl.celestial_guard_mode',
        '__cycle_celestial_guard_mode__',
        'celestial_guard_mode',
        '천체 안전 가드',
        'Celestial safety guard',
        _CELESTIAL_GUARD_LABELS,
        'balanced',
    ),
    (
        'ctrl.post_jump_behavior',
        '__cycle_post_jump_behavior__',
        'post_jump_behavior',
        '도약 후 자동 안전 동작',
        'Post-jump behavior',
        _POST_JUMP_LABELS,
        'dethrottle_only',
    ),
    (
        'ctrl.beacon_detour_policy',
        '__cycle_beacon_detour_policy__',
        'beacon_detour_policy',
        '비콘 우회 정책',
        'Beacon detour policy',
        _DETOUR_POLICY_LABELS,
        'auto',
    ),
    (
        'ctrl.celestial_audio_mode',
        '__cycle_celestial_audio_mode__',
        'celestial_audio_mode',
        '천체 근접 오디오',
        'Celestial audio mode',
        _AUDIO_MODE_LABELS,
        'auto',
    ),
)

_ACTION_TO_SPEC = {spec[1]: spec for spec in _SAFETY_AXIS_SPECS}


def _format_axis_value(label_map: dict[str, tuple[str, str]], val: str) -> str:
    pair = label_map.get(val)
    return pick(pair[0], pair[1]) if pair is not None else val


def _read_setting_value(raw: Any, key: str, default: str) -> str:
    if isinstance(raw, Mapping):
        val = raw.get(key)
    else:
        val = getattr(raw, key, None)
    return val if isinstance(val, str) and val else default


def build_celestial_safety_dashboard_items(
    item_cls: type[Any],
    *,
    celestial_settings_getter: Callable[[], Any] | None = None,
    on_cycle_celestial_setting: Callable[[str], Any] | None = None,
    post_jump_avoidance_getter: Callable[[], Any] | None = None,
    on_toggle_post_jump_avoidance: Callable[[], Any] | None = None,
) -> list[Any]:
    """Return dashboard control items for the 4-axis safety controls (or legacy toggle fallback)."""
    if callable(celestial_settings_getter) and callable(on_cycle_celestial_setting):
        try:
            raw = celestial_settings_getter()
        except Exception:
            raw = None
        items: list[Any] = []
        for item_id, action_name, key, lbl_ko, lbl_en, label_map, default in _SAFETY_AXIS_SPECS:
            cur_val = _read_setting_value(raw, key, default)
            items.append(item_cls(
                item_id,
                pick(lbl_ko, lbl_en),
                t('{val} (Enter로 전환)', '{val} (Enter to cycle)', val=_format_axis_value(label_map, cur_val)),
                action_name=action_name,
                action_context='internal',
            ))
        return items

    if callable(post_jump_avoidance_getter) and callable(on_toggle_post_jump_avoidance):
        avoid_on = bool(post_jump_avoidance_getter())
        return [item_cls(
            'ctrl.post_jump_avoidance',
            pick('도약 후 자동 안전 회피', 'Post-jump star avoidance'),
            pick('켜짐 (Enter로 끄기)', 'On (Enter to turn off)')
            if avoid_on
            else pick('꺼짐 (Enter로 켜기)', 'Off (Enter to turn on)'),
            action_name='__toggle_post_jump_avoidance__',
            action_context='internal',
        )]
    return []


def handle_celestial_safety_dashboard_action(
    action_name: str,
    *,
    on_cycle_celestial_setting: Callable[[str], Any] | None = None,
    on_toggle_post_jump_avoidance: Callable[[], Any] | None = None,
) -> str | None:
    """Execute a dashboard celestial-safety control action and return localized speech text."""
    spec = _ACTION_TO_SPEC.get(action_name)
    if spec is not None and callable(on_cycle_celestial_setting):
        _item_id, _act, key, lbl_ko, lbl_en, label_map, default = spec
        new_val = on_cycle_celestial_setting(key)
        resolved = new_val if isinstance(new_val, str) and new_val else default
        return t('{label}: {val}', '{label}: {val}', label=pick(lbl_ko, lbl_en), val=_format_axis_value(label_map, resolved))

    if action_name == '__toggle_post_jump_avoidance__' and callable(on_toggle_post_jump_avoidance):
        now_on = bool(on_toggle_post_jump_avoidance())
        state_lbl = pick('켜짐', 'on') if now_on else pick('꺼짐', 'off')
        return t('도약 후 자동 안전 회피 {state}', 'Post-jump star avoidance {state}', state=state_lbl)
    return None
