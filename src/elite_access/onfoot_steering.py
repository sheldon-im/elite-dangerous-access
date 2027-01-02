"""Pure manual Odyssey on-foot steering helpers and read-only live yaw-rate tracker.

Automatic synthetic arrow-key steering (Tier 2) has been removed so keyboard input
remains 100% player-owned. This module keeps:
- ``OnFootYawTracker``: thread-free read-only yaw-rate estimator for 50 Hz fast polling
  and adaptive Vernier release timing.
- ``execute_onfoot_fine_turn``: player-triggered single-step ``Shift+Arrow`` fine look.
- Re-exported binding/VK/sensitivity resolvers from ``onfoot_preset_specs.py``.
"""
from __future__ import annotations

from collections import deque
import math
import time
from typing import Any, Callable

from elite_access.onfoot_preset_specs import (
    DEFAULT_ONFOOT_TURN_KEYS,
    DEFAULT_ONFOOT_YAW_KEYS,
    ONFOOT_PULSE_REF_SENSITIVITY,
    _norm_az,
    compute_pose_yaw_deg,
    extract_onfoot_rotate_sensitivity,
    resolve_onfoot_move_vks,
    resolve_onfoot_repeat_vks,
    resolve_onfoot_turn_keys,
    resolve_onfoot_turn_vk_map,
    resolve_onfoot_walk_vks,
    resolve_onfoot_yaw_keys,
)

_YAW_VEL_MIN_DT_S = 0.14
_YAW_VEL_MAX_DT_S = 0.45
_YAW_ACTIVE_MIN_DPS = 8.0

_FINE_TURN_MOUSE_BASE_YAW = 56.0
_FINE_TURN_MOUSE_BASE_PITCH = 42.0
_FINE_TURN_KEY_YAW_S = 0.032
_FINE_TURN_KEY_PITCH_S = 0.025
FINE_TURN_ACTION_MAP: dict[str, tuple[str, str, int]] = {
    'fine_turn_left': ('HumanoidRotateLeftButton', 'yaw', -1),
    'fine_turn_right': ('HumanoidRotateRightButton', 'yaw', +1),
    'fine_pitch_up': ('HumanoidPitchUpButton', 'pitch', -1),
    'fine_pitch_down': ('HumanoidPitchDownButton', 'pitch', +1),
}


class OnFootYawTracker:
    """Thread-free, read-only camera yaw angular velocity tracker (deg/s)."""

    def __init__(self, *, clock_ns: Callable[[], int] = time.perf_counter_ns) -> None:
        self._clock_ns = clock_ns
        self._history: deque[tuple[float, float]] = deque(maxlen=24)
        self._measured_yaw_dps: float | None = None
        self._last_update_s: float = 0.0
        self._last_active_s: float = 0.0

    @property
    def measured_yaw_dps(self) -> float | None:
        return self._measured_yaw_dps

    def reset(self) -> None:
        self._history.clear()
        self._measured_yaw_dps = None
        self._last_update_s = 0.0
        self._last_active_s = 0.0

    def update_heading(self, heading_deg: float | None) -> float | None:
        """Record one live camera yaw sample (deg) and return instantaneous rate (deg/s) if valid."""
        if heading_deg is None or not math.isfinite(heading_deg):
            return None
        now_s = self._clock_ns() / 1_000_000_000.0
        h = float(heading_deg) % 360.0
        self._history.append((now_s, h))
        self._last_update_s = now_s
        ref = next(
            ((ht, hh) for ht, hh in self._history if _YAW_VEL_MIN_DT_S <= (now_s - ht) <= _YAW_VEL_MAX_DT_S),
            None,
        )
        if ref is None:
            return None
        dps = abs(_norm_az(h - ref[1])) / (now_s - ref[0])
        if dps >= _YAW_ACTIVE_MIN_DPS:
            self._measured_yaw_dps = round(dps, 1)
            self._last_active_s = now_s
            return self._measured_yaw_dps
        return round(dps, 1)

    def recent_yaw_dps(self, max_age_s: float = 0.35) -> float:
        """Return measured yaw speed (deg/s) if active within ``max_age_s``, else ``0.0``."""
        if self._measured_yaw_dps is None or self._last_active_s <= 0.0:
            return 0.0
        now_s = self._clock_ns() / 1_000_000_000.0
        if (now_s - self._last_active_s) <= max(0.05, float(max_age_s)):
            return float(self._measured_yaw_dps)
        return 0.0

    def status(self) -> dict[str, Any]:
        return {'measured_yaw_dps': self._measured_yaw_dps}


def execute_onfoot_fine_turn(runtime: Any, action: str) -> None:
    """Execute one player-triggered ``Shift+Arrow`` fine camera turn."""
    from .ui import UIProvider
    from .windows import InputGuard, foreground_pid

    spec = FINE_TURN_ACTION_MAP.get(action)
    if spec is None or getattr(runtime, 'engine', None) is None:
        return
    if (
        runtime.stop.is_set()
        or not runtime.state.get('product_running')
        or runtime.retained_game().get('status') != 'running'
    ):
        return
    game = runtime.state.get('game')
    gui_val = runtime._read_valid_state('navigation.gui_focus')
    gui_focus = gui_val if type(gui_val) is int else None
    if not isinstance(game, dict) or foreground_pid() != game.get('pid') or runtime._is_onfoot_menu_open(gui_focus):
        return

    bind_action, axis, direction = spec
    bindings = runtime.bindings if isinstance(runtime.bindings, dict) else {}
    mouse_cfg = bindings.get('on_foot_mouse_look') if isinstance(bindings.get('on_foot_mouse_look'), dict) else {}
    x_mode, y_mode = str(mouse_cfg.get('x_mode') or ''), str(mouse_cfg.get('y_mode') or '')
    try:
        sens = float(mouse_cfg.get('sensitivity', 3.0))
    except (TypeError, ValueError):
        sens = 3.0
    sens = max(0.5, min(20.0, sens))

    guard = InputGuard(game, runtime.stop)
    sent_method = ''
    try:
        if axis == 'yaw' and x_mode == 'Bindings_MouseYaw':
            step = max(18, min(140, int(round(_FINE_TURN_MOUSE_BASE_YAW * 3.0 / sens))))
            guard.move_mouse(direction * step, 0)
            sent_method = f'mouse_yaw:{direction * step}'
        elif axis == 'pitch' and y_mode == 'Bindings_MousePitch':
            step = max(14, min(110, int(round(_FINE_TURN_MOUSE_BASE_PITCH * 3.0 / sens))))
            guard.move_mouse(0, direction * step)
            sent_method = f'mouse_pitch:{direction * step}'
        else:
            on_foot_actions = bindings.get('actions_by_context', {}).get('on_foot', {})
            entries = on_foot_actions.get(bind_action) if isinstance(on_foot_actions, dict) else None
            entry = entries[0] if isinstance(entries, list) and entries and isinstance(entries[0], dict) else None
            if entry is None or not entry.get('key'):
                return
            pulse_s = _FINE_TURN_KEY_YAW_S if axis == 'yaw' else _FINE_TURN_KEY_PITCH_S
            guard.press(entry['key'], list(entry.get('modifiers') or []), seconds=pulse_s)
            sent_method = f"key_pulse:{entry['key']}:{pulse_s:.3f}s"
    except Exception:
        return

    runtime.record('system', 'onfoot_fine_turn', {'action': action, 'method': sent_method})
    if not runtime.stop.wait(0.04) and isinstance(runtime.provider, UIProvider):
        fresh = runtime.provider.request_humanoid_snapshot(timeout=0.18)
        if not runtime._refresh_owner_after_blocking_call() or fresh is None:
            return
        runtime._latest_humanoid_snap = fresh
        runtime.onfoot_scanner.update_snapshot(fresh)
        active_beacon = bool(runtime.onfoot_scanner.beacon_enabled and fresh.on_foot)
        tracked = runtime.onfoot_scanner.tracked_target() if active_beacon else None
        guidance = runtime._compute_path_guidance(tracked, snapshot=fresh) if tracked is not None else None
        interact_ready = runtime._is_interact_prompt_ready(fresh, tracked) if tracked is not None else False
        eg = getattr(runtime, '_onfoot_elevator_exit', None)
        exit_tgt = eg.current_target(fresh) if (not active_beacon and eg is not None and eg.active) else None
        beacon = getattr(runtime, 'onfoot_beacon', None)
        if beacon is not None and (active_beacon or exit_tgt is not None):
            steer_tgt = (guidance.steer_target if guidance is not None else tracked) if active_beacon else exit_tgt
            ft_inter = guidance.intermediate_waypoint_count if (active_beacon and guidance is not None) else 0
            ft_blk, ft_sign = runtime._lead_guide_clearance_hints(
                fresh, runtime._latest_humanoid_navmesh(), runtime._ensure_onfoot_detour_tracker(), steer_tgt, inter_cnt=ft_inter,
            )
            beacon.update_target(
                steer_tgt, hard_suppressed=False, directional_muted=interact_ready,
                forward_blocked=ft_blk, preferred_turn_sign=ft_sign,
            )
            if not interact_ready:
                beacon.trigger_immediate()
        events = runtime.onfoot_monitor.update(
            fresh, menu_open=False, foreground=True, tracked_target=tracked,
            guidance=guidance, navmesh=runtime._latest_humanoid_navmesh(),
        )
        if events.play_arrival_cue:
            runtime._ensure_onfoot_beacon().play_arrival_cue()
        runtime._deliver_onfoot_texts(list(events.messages), 'onfoot:fine')


__all__ = [
    'DEFAULT_ONFOOT_TURN_KEYS',
    'DEFAULT_ONFOOT_YAW_KEYS',
    'FINE_TURN_ACTION_MAP',
    'ONFOOT_PULSE_REF_SENSITIVITY',
    'OnFootYawTracker',
    'compute_pose_yaw_deg',
    'execute_onfoot_fine_turn',
    'extract_onfoot_rotate_sensitivity',
    'resolve_onfoot_move_vks',
    'resolve_onfoot_repeat_vks',
    'resolve_onfoot_turn_keys',
    'resolve_onfoot_turn_vk_map',
    'resolve_onfoot_walk_vks',
    'resolve_onfoot_yaw_keys',
]
