"""Odyssey on-foot scanner and manual fine-turn hotkeys mixin for ``DashboardKeyGate``."""
from __future__ import annotations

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
    """Thread-safe Odyssey on-foot scanner hotkeys for ``DashboardKeyGate``."""

    def _init_onfoot_gate_state(self) -> None:
        self._on_foot_scanner_active: bool = False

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
        if not shift_down:
            onfoot_cmd = ONFOOT_PLAIN_HOTKEYS.get(vk)
            if onfoot_cmd is not None:
                self._suppressed_vks.add(vk)
                self._enqueue(onfoot_cmd)
                return True
        elif _VK_LSHIFT not in self._held_modifiers:
            fine_cmd = ONFOOT_SHIFT_HOTKEYS.get(vk)
            if fine_cmd is not None:
                self._suppressed_vks.add(vk)
                self._enqueue(fine_cmd)
                return True
        return False
