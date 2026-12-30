"""Odyssey on-foot scanner hotkeys and plain-arrow turn damper mixin for ``DashboardKeyGate``."""
from __future__ import annotations

import threading

from .dashboard import VK_DOWN, VK_LEFT, VK_RIGHT, VK_UP

VK_PRIOR = 0x21  # PageUp
VK_NEXT = 0x22   # PageDown
VK_END = 0x23
VK_HOME = 0x24
_VK_LSHIFT = 0xA0

ONFOOT_PLAIN_HOTKEYS: dict[int, str] = {
    VK_PRIOR: 'onfoot:prev_target',
    VK_NEXT: 'onfoot:next_target',
    VK_HOME: 'onfoot:announce_current',
    VK_END: 'onfoot:toggle_beacon',
}
ONFOOT_CTRL_HOTKEYS: dict[int, str] = {
    VK_PRIOR: 'onfoot:prev_category',
    VK_NEXT: 'onfoot:next_category',
    VK_END: 'onfoot:announce_orientation',
}
ONFOOT_SHIFT_HOTKEYS: dict[int, str] = {
    VK_LEFT: 'onfoot:fine_turn_left',
    VK_RIGHT: 'onfoot:fine_turn_right',
    VK_UP: 'onfoot:fine_pitch_up',
    VK_DOWN: 'onfoot:fine_pitch_down',
}


class OnFootKeyGateMixin:
    """Thread-safe Odyssey on-foot scanner hotkeys and arrow-turn damper state for ``DashboardKeyGate``."""

    def _init_onfoot_gate_state(self) -> None:
        self._on_foot_scanner_active: bool = False
        self._onfoot_damper_active: bool = False
        self._onfoot_damper_vk_map: dict[int, str] = {}
        self._onfoot_damper_held: list[tuple[int, str]] = []
        self._onfoot_damper_pending_tap: str | None = None
        self._onfoot_damper_last_release_mono: float = 0.0
        self._onfoot_damper_wake: threading.Event | None = None

    def _clear_onfoot_damper_locked(self, *, wake: bool = True) -> threading.Event | None:
        self._onfoot_damper_held.clear()
        self._onfoot_damper_pending_tap = None
        ev = self._onfoot_damper_wake
        if wake and ev is not None:
            ev.set()
        return ev

    def configure_onfoot_turn_damper(
        self,
        *,
        active: bool | None = None,
        vk_to_axis: dict[int, str] | None = None,
        wake_event: threading.Event | None = None,
    ) -> None:
        """Enable plain-arrow on-foot rotation damping (PWM) while the damper worker is live."""
        wake_to_set = None
        with self._lock:
            if wake_event is not None:
                self._onfoot_damper_wake = wake_event
            if vk_to_axis is not None:
                self._onfoot_damper_vk_map = {
                    int(vk): str(axis)
                    for vk, axis in vk_to_axis.items()
                    if type(vk) is int and 1 <= vk <= 255 and vk not in self._MODIFIER_VKS and axis
                }
            if active is not None:
                self._onfoot_damper_active = bool(active)
                if not self._onfoot_damper_active:
                    wake_to_set = self._clear_onfoot_damper_locked(wake=False)
        if wake_to_set is not None:
            wake_to_set.set()

    def consume_onfoot_damper_state(self) -> tuple[str | None, str | None, float]:
        """Atomically read ``(held_axis, pending_tap_axis, last_release_mono)`` and clear pending tap."""
        with self._lock:
            held_axis = self._onfoot_damper_held[-1][1] if self._onfoot_damper_held else None
            tap_axis = self._onfoot_damper_pending_tap
            self._onfoot_damper_pending_tap = None
            return held_axis, tap_axis, self._onfoot_damper_last_release_mono

    def _handle_onfoot_release_locked(self, vk: int) -> None:
        if not self._onfoot_damper_held:
            return
        before = len(self._onfoot_damper_held)
        self._onfoot_damper_held = [item for item in self._onfoot_damper_held if item[0] != vk]
        if len(self._onfoot_damper_held) != before:
            self._onfoot_damper_last_release_mono = float(self._clock())
            if self._onfoot_damper_wake is not None:
                self._onfoot_damper_wake.set()

    def _handle_onfoot_ctrl_key_locked(self, vk: int, *, alt_down: bool, shift_down: bool) -> bool:
        if (alt_down or shift_down or self._open or self._in_game_blocked
                or self._text_input_blocked or not self._on_foot_scanner_active):
            return False
        cmd = ONFOOT_CTRL_HOTKEYS.get(vk)
        if cmd is None:
            return False
        if vk in self._suppressed_vks:
            return True
        self._suppressed_vks.add(vk)
        self._enqueue(cmd)
        return True

    def _handle_onfoot_closed_key_locked(
        self, vk: int, *, alt_down: bool, ctrl_down: bool, shift_down: bool,
    ) -> bool:
        if not self._on_foot_scanner_active or self._in_game_blocked or self._text_input_blocked:
            return False
        if alt_down or ctrl_down:
            return False
        if not shift_down and self._onfoot_damper_active:
            damper_axis = self._onfoot_damper_vk_map.get(vk)
            if damper_axis is not None:
                self._suppressed_vks.add(vk)
                self._onfoot_damper_held = [item for item in self._onfoot_damper_held if item[0] != vk]
                self._onfoot_damper_held.append((vk, damper_axis))
                self._onfoot_damper_pending_tap = damper_axis
                if self._onfoot_damper_wake is not None:
                    self._onfoot_damper_wake.set()
                return True
        if not shift_down:
            onfoot_cmd = ONFOOT_PLAIN_HOTKEYS.get(vk)
            if onfoot_cmd is not None:
                self._suppressed_vks.add(vk)
                self._enqueue(onfoot_cmd)
                return True
        elif not self._onfoot_damper_active and _VK_LSHIFT not in self._held_modifiers:
            fine_cmd = ONFOOT_SHIFT_HOTKEYS.get(vk)
            if fine_cmd is not None:
                self._suppressed_vks.add(vk)
                self._enqueue(fine_cmd)
                return True
        return False
