"""Pure modal key-interception gate for the '/' dashboard.

Called synchronously from WindowsInputObserver._callback only when the owned
Elite Dangerous window is foreground and the key is not injected. Never performs
I/O, NVDA calls, or blocking waits.
"""
from __future__ import annotations

import queue
import threading
import time
from typing import Callable, Iterable

from .dashboard import (
    QUICK_KEY_MAP, VK_DOWN, VK_ESCAPE, VK_LEFT, VK_OEM_2, VK_RETURN,
    VK_RIGHT, VK_SPACE, VK_UP,
)
from .dashboard_input_onfoot import (
    ONFOOT_CTRL_HOTKEYS,
    ONFOOT_PLAIN_HOTKEYS,
    ONFOOT_SHIFT_HOTKEYS,
    VK_END,
    VK_HOME,
    VK_NEXT,
    VK_PRIOR,
    OnFootKeyGateMixin,
)

_VK_LSHIFT = 0xA0
_VK_SHIFT = frozenset({0x10, _VK_LSHIFT, 0xA1})
_VK_CTRL = frozenset({0x11, 0xA2, 0xA3})
_VK_LEFT_ALT = 0xA4
_VK_RIGHT_ALT = 0xA5
_VK_ALT = frozenset({0x12, _VK_LEFT_ALT, _VK_RIGHT_ALT})
_VK_MODIFIERS = _VK_SHIFT | _VK_CTRL | _VK_ALT
FLIGHT_REPEAT_DEBOUNCE_S = 0.150
VK_TAB = 0x09
VK_BACK = 0x08
VK_DIVIDE = 0x6F  # Numpad '/' key
_MAP_PANEL_NAV_VKS = frozenset({VK_LEFT, VK_RIGHT, VK_UP, VK_DOWN, VK_TAB, VK_BACK, VK_ESCAPE})

# One-stroke flight telemetry hotkeys outside the '/' modal dashboard (Left Alt + letter).
# Strictly Left Alt only so Right Alt (Korean Hangul/English toggle) is never affected.
FLIGHT_HOTKEY_MAP: dict[str, str] = {
    's': 'speed',
    'd': 'distance',
    'h': 'vitals',
    'v': 'summary',
    'c': 'compass_beacon',
    'g': 'compass_angle',
    'r': 'route_status',
    'm': 'ship_messages',
    'o': 'objectives',
    'p': 'planetary_status',
    'a': 'attitude_beacon',
    'l': 'docking_status',
    't': 'combat_status',
    'b': 'radar_status',
    'f': 'star_status',
    'e': 'hostile_status',
    'u': 'universe_status',
    'n': 'mining_sonar',
    'k': 'mining_status',
    'x': 'celestial_bypass',
}

# Left Alt + arrows drive the active non-focusable review cursor. Each axis is claimed
# only while the active surface uses it, so unused arrows still pass through to the game.
REVIEW_CURSOR_VK_MAP: dict[int, tuple[str, str]] = {
    VK_UP: ('review_up', 'vertical'),
    VK_DOWN: ('review_down', 'vertical'),
    VK_LEFT: ('review_left', 'horizontal'),
    VK_RIGHT: ('review_right', 'horizontal'),
}
LINE_READER_VK_MAP: dict[int, str] = {
    VK_UP: 'review_up',
    VK_DOWN: 'review_down',
}
_DEFAULT_REVIEW_REPEAT_INTERVAL_S = 0.06

# Galaxy Map (GuiFocus == 6, outside text search inputs) step keys (plain) and Left Alt action hotkeys.
GALAXY_MAP_PLAIN_HOTKEY_MAP: dict[str, str] = {
    'j': 'map_prev',
    'k': 'map_next',
}
GALAXY_MAP_HOTKEY_MAP: dict[str, str] = {
    'i': 'map_detail',
    'c': 'map_copy',
    'f': 'map_filter',
    's': 'map_sort',
    'd': 'map_direction',
    'r': 'map_refresh',
}
_GALAXY_MAP_REPEAT_TOPICS: frozenset[str] = frozenset({'map_prev', 'map_next'})
_DEFAULT_MAP_STEP_REPEAT_INTERVAL_S = 0.06


class DashboardKeyGate(OnFootKeyGateMixin):
    """Thread-safe modal key filter for the '/' dashboard, flight hotkeys, and boost safety guard."""

    _MODIFIER_VKS = _VK_MODIFIERS

    def __init__(self, *, wake_event: threading.Event | None = None,
                 toggle_vk: int = VK_OEM_2, require_alt: bool = False,
                 _clock: Callable[[], float] = time.monotonic,
                 review_repeat_interval_s: float = _DEFAULT_REVIEW_REPEAT_INTERVAL_S,
                 map_repeat_interval_s: float = _DEFAULT_MAP_STEP_REPEAT_INTERVAL_S) -> None:
        self._lock = threading.Lock()
        self._clock = _clock
        self._review_repeat_interval_s = max(0.02, float(review_repeat_interval_s))
        self._map_step_repeat_interval_s = max(0.02, float(map_repeat_interval_s))
        self._open = False
        self._in_game_blocked = False
        self._text_input_blocked = False
        self._review_v_active = False
        self._review_h_active = False
        self._review_v_repeat = False
        self._review_h_repeat = False
        self._review_next_repeat_mono: dict[int, float] = {}
        self._galaxy_map_active = False
        self._galaxy_map_select_active = False
        self._map_canvas_active = True
        self._map_ui_active = False
        self._map_select_armed = False
        self._map_snap_running = False
        self._toggle_vk = toggle_vk
        self._require_alt = require_alt
        self._held_modifiers: set[int] = set()
        self._suppressed_vks: set[int] = set()
        self._map_step_next_repeat_mono: dict[int, float] = {}
        self._toggle_attempts = 0
        self._last_reject_reason: str | None = None
        self._boost_guard_enabled: bool = True
        self._boost_guard_active: bool = False
        self._boost_guard_reason: str | None = None
        self._boost_guard_vk: int = VK_TAB
        self._boost_override_window_s: float = 1.5
        self._boost_override_until: float = 0.0
        self._boost_guard_blocks: int = 0
        self._flight_repeat_active: bool = False
        self._flight_repeat_clear_deadline: float | None = None
        self._flight_axis_vks: frozenset[int] = frozenset()
        self._held_flight_repeat_vks: set[int] = set()
        self._flight_repeat_suppressed_count: int = 0
        self._init_onfoot_gate_state()
        self._map_focus_guard_active: bool = False
        self._map_focus_tab_enabled: bool = False
        self._map_focus_block_up: bool = False
        self._map_focus_block_down: bool = False
        self._map_focus_block_right: bool = False
        self._map_focus_up_vks: frozenset[int] = frozenset({VK_UP})
        self._map_focus_down_vks: frozenset[int] = frozenset({VK_DOWN})
        self._map_focus_left_vks: frozenset[int] = frozenset({VK_LEFT})
        self._map_focus_right_vks: frozenset[int] = frozenset({VK_RIGHT})
        self._map_focus_back_vks: frozenset[int] = frozenset({0x08})
        self._map_focus_guard_until_mono: float = 0.0
        self.commands: queue.SimpleQueue[str] = queue.SimpleQueue()
        self.wake_event = wake_event or threading.Event()

    def _is_flight_repeat_active_locked(self) -> bool:
        if not self._flight_repeat_active:
            return False
        if self._flight_repeat_clear_deadline is not None and float(self._clock()) >= self._flight_repeat_clear_deadline:
            self._flight_repeat_active = False
            self._flight_repeat_clear_deadline = None
            self._held_flight_repeat_vks.clear()
            return False
        return True

    def status(self) -> dict:
        with self._lock:
            repeat_active = self._is_flight_repeat_active_locked()
            return {
                'open': self._open,
                'toggle_vk': self._toggle_vk,
                'require_alt': self._require_alt,
                'in_game_blocked': self._in_game_blocked,
                'text_input_blocked': self._text_input_blocked,
                'review_v_active': self._review_v_active,
                'review_h_active': self._review_h_active,
                'line_reader_active': self._review_v_active,
                'galaxy_map_active': self._galaxy_map_active,
                'toggle_attempts': self._toggle_attempts,
                'last_reject_reason': self._last_reject_reason,
                'boost_guard_enabled': self._boost_guard_enabled,
                'boost_guard_active': self._boost_guard_active,
                'boost_guard_reason': self._boost_guard_reason,
                'boost_guard_vk': self._boost_guard_vk,
                'boost_guard_blocks': self._boost_guard_blocks,
                'flight_repeat_active': repeat_active,
                'flight_axis_vks_count': len(self._flight_axis_vks),
                'flight_repeat_suppressed_count': self._flight_repeat_suppressed_count,
                'on_foot_scanner_active': self._on_foot_scanner_active,
                'onfoot_damper_active': self._onfoot_damper_active,
                'onfoot_damper_vks_count': len(self._onfoot_damper_vk_map),
            }

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._open

    def configure(self, *, toggle_vk: int | None = None, require_alt: bool | None = None,
                  text_input_blocked: bool | None = None,
                  in_game_blocked: bool | None = None,
                  review_v_active: bool | None = None,
                  review_h_active: bool | None = None,
                  review_v_repeat: bool | None = None,
                  review_h_repeat: bool | None = None,
                  line_reader_active: bool | None = None,
                  galaxy_map_active: bool | None = None,
                  galaxy_map_select_active: bool | None = None,
                  on_foot_scanner_active: bool | None = None) -> None:
        with self._lock:
            eff_v = review_v_active if review_v_active is not None else line_reader_active
            if eff_v is not None:
                self._review_v_active = bool(eff_v)
                if not self._review_v_active:
                    self._review_next_repeat_mono.pop(VK_UP, None)
                    self._review_next_repeat_mono.pop(VK_DOWN, None)
            if review_h_active is not None:
                self._review_h_active = bool(review_h_active)
                if not self._review_h_active:
                    self._review_next_repeat_mono.pop(VK_LEFT, None)
                    self._review_next_repeat_mono.pop(VK_RIGHT, None)
            if review_v_repeat is not None:
                self._review_v_repeat = bool(review_v_repeat)
                if not self._review_v_repeat:
                    self._review_next_repeat_mono.pop(VK_UP, None)
                    self._review_next_repeat_mono.pop(VK_DOWN, None)
            if review_h_repeat is not None:
                self._review_h_repeat = bool(review_h_repeat)
                if not self._review_h_repeat:
                    self._review_next_repeat_mono.pop(VK_LEFT, None)
                    self._review_next_repeat_mono.pop(VK_RIGHT, None)
            if toggle_vk is not None:
                self._toggle_vk = toggle_vk
            if require_alt is not None:
                self._require_alt = bool(require_alt)
            if in_game_blocked is not None:
                self._in_game_blocked = bool(in_game_blocked)
            if self._in_game_blocked:
                self._flight_repeat_active = False
                self._flight_repeat_clear_deadline = None
                self._held_flight_repeat_vks.clear()
                self._review_v_active = False
                self._review_h_active = False
                self._review_v_repeat = False
                self._review_h_repeat = False
                self._review_next_repeat_mono.clear()
                self._map_step_next_repeat_mono.clear()
                self._map_canvas_active = True
                self._map_ui_active = False
                self._map_select_armed = False
                self._map_snap_running = False
                self._map_focus_guard_active = False
                self._map_focus_tab_enabled = False
                self._map_focus_block_up = False
                self._map_focus_block_down = False
                self._map_focus_block_right = False
                self._map_focus_guard_until_mono = 0.0
                self._boost_override_until = 0.0
                self._on_foot_scanner_active = False
                self._clear_onfoot_damper_locked()
            if text_input_blocked is not None:
                self._text_input_blocked = bool(text_input_blocked)
                if self._text_input_blocked and self._flight_repeat_clear_deadline is not None:
                    self._flight_repeat_active = False
                    self._flight_repeat_clear_deadline = None
                    self._held_flight_repeat_vks.clear()
            if on_foot_scanner_active is not None:
                self._on_foot_scanner_active = bool(on_foot_scanner_active) and not self._in_game_blocked
                if not self._on_foot_scanner_active:
                    self._clear_onfoot_damper_locked()
            if galaxy_map_active is not None:
                self._galaxy_map_active = bool(galaxy_map_active)
                if not self._galaxy_map_active:
                    self._map_step_next_repeat_mono.clear()
                    self._map_select_armed = False
                    self._map_snap_running = False
            if self._text_input_blocked and not self._galaxy_map_active and not self._map_ui_active:
                self._review_next_repeat_mono.clear()
            if galaxy_map_select_active is not None:
                self._galaxy_map_select_active = bool(galaxy_map_select_active)
                if not self._galaxy_map_select_active:
                    self._map_select_armed = False

    def set_galaxy_map_snap_state(
        self,
        *,
        running: bool | None = None,
        armed: bool | None = None,
        select_active: bool | None = None,
        map_canvas_active: bool | None = None,
        map_ui_active: bool | None = None,
    ) -> None:
        """Update Space-to-snap armed/running flags from the product worker thread."""
        with self._lock:
            if select_active is not None:
                self._galaxy_map_select_active = bool(select_active) and self._galaxy_map_active
                if not self._galaxy_map_select_active:
                    self._map_select_armed = False
            if map_canvas_active is not None:
                self._map_canvas_active = bool(map_canvas_active)
                if not self._map_canvas_active:
                    self._map_step_next_repeat_mono.clear()
            if map_ui_active is not None:
                self._map_ui_active = bool(map_ui_active)
                if self._text_input_blocked and not self._galaxy_map_active and not self._map_ui_active:
                    self._review_next_repeat_mono.clear()
            if running is not None:
                self._map_snap_running = bool(running)
            if armed is not None:
                self._map_select_armed = bool(armed) and self._galaxy_map_select_active

    def configure_map_focus_guard(
        self,
        *,
        active: bool = False,
        tab_enabled: bool = False,
        block_up: bool = False,
        block_down: bool = False,
        block_right: bool = False,
        up_vks: Iterable[int] | None = None,
        down_vks: Iterable[int] | None = None,
        left_vks: Iterable[int] | None = None,
        right_vks: Iterable[int] | None = None,
        back_vks: Iterable[int] | None = None,
        ttl_s: float = 1.2,
    ) -> None:
        """Configure MapUIApp edge boundary guard and Tab/Shift+Tab zone switching."""
        with self._lock:
            if up_vks is not None:
                self._map_focus_up_vks = frozenset(int(v) for v in up_vks if type(v) is int and 1 <= v <= 255)
            if down_vks is not None:
                self._map_focus_down_vks = frozenset(int(v) for v in down_vks if type(v) is int and 1 <= v <= 255)
            if left_vks is not None:
                self._map_focus_left_vks = frozenset(int(v) for v in left_vks if type(v) is int and 1 <= v <= 255)
            if right_vks is not None:
                self._map_focus_right_vks = frozenset(int(v) for v in right_vks if type(v) is int and 1 <= v <= 255)
            if back_vks is not None:
                self._map_focus_back_vks = frozenset(int(v) for v in back_vks if type(v) is int and 1 <= v <= 255)
            self._map_focus_tab_enabled = bool(tab_enabled)
            self._map_focus_guard_active = bool(active)
            if active:
                self._map_focus_block_up = bool(block_up)
                self._map_focus_block_down = bool(block_down)
                self._map_focus_block_right = bool(block_right)
                self._map_focus_guard_until_mono = float(self._clock()) + max(0.05, float(ttl_s))
            else:
                self._map_focus_block_up = False
                self._map_focus_block_down = False
                self._map_focus_block_right = False
                self._map_focus_guard_until_mono = 0.0

    def configure_boost_guard(
        self,
        *,
        enabled: bool | None = None,
        active: bool | None = None,
        reason: str | None = None,
        boost_vk: int | None = None,
        override_window_s: float | None = None,
    ) -> None:
        """Configure the Tab boost misfire safety guard (double-tap within window overrides)."""
        with self._lock:
            if enabled is not None:
                self._boost_guard_enabled = bool(enabled)
                if not self._boost_guard_enabled:
                    self._boost_override_until = 0.0
            if active is not None:
                new_active = bool(active)
                if not new_active:
                    self._boost_override_until = 0.0
                    if reason is None:
                        self._boost_guard_reason = None
                self._boost_guard_active = new_active
            if reason is not None:
                self._boost_guard_reason = str(reason) if reason else None
            if boost_vk is not None:
                self._boost_guard_vk = int(boost_vk)
            if override_window_s is not None:
                self._boost_override_window_s = max(0.0, float(override_window_s))

    def configure_flight_repeat_filter(
        self, *, active: bool | None = None, axis_vks: Iterable[int] | None = None, debounce_s: float = 0.0,
    ) -> None:
        """Suppress OS key auto-repeat for verified movement/look keys (debounced on transient False)."""
        with self._lock:
            if axis_vks is not None:
                cleaned = frozenset(
                    int(vk) for vk in axis_vks
                    if type(vk) is int and 1 <= vk <= 255 and vk not in _VK_MODIFIERS
                )
                if cleaned != self._flight_axis_vks:
                    self._flight_axis_vks = cleaned
                    self._held_flight_repeat_vks.clear()
            if active is not None:
                if active:
                    self._flight_repeat_active = True
                    self._flight_repeat_clear_deadline = None
                elif float(debounce_s) <= 0.0 or self._open or self._in_game_blocked or self._text_input_blocked:
                    self._flight_repeat_active = False
                    self._flight_repeat_clear_deadline = None
                    self._held_flight_repeat_vks.clear()
                elif self._flight_repeat_active:
                    now = float(self._clock())
                    if self._flight_repeat_clear_deadline is None:
                        self._flight_repeat_clear_deadline = now + float(debounce_s)
                    if now >= self._flight_repeat_clear_deadline:
                        self._flight_repeat_active = False
                        self._flight_repeat_clear_deadline = None
                        self._held_flight_repeat_vks.clear()

    def force_close(self) -> None:
        """Close dashboard immediately on foreground loss, stop, or error."""
        with self._lock:
            was_open = self._open
            self._open = False
            self._held_modifiers.clear()
            self._suppressed_vks.clear()
            self._map_step_next_repeat_mono.clear()
            self._map_canvas_active = False
            self._map_ui_active = False
            self._map_select_armed = False
            self._map_snap_running = False
            self._map_focus_guard_active = False
            self._map_focus_tab_enabled = False
            self._map_focus_block_up = False
            self._map_focus_block_down = False
            self._map_focus_block_right = False
            self._map_focus_guard_until_mono = 0.0
            self._held_flight_repeat_vks.clear()
            self._flight_repeat_active = False
            self._flight_repeat_clear_deadline = None
            self._line_reader_active = False
            self._review_v_active = False
            self._review_h_active = False
            self._review_v_repeat = False
            self._review_h_repeat = False
            self._review_next_repeat_mono.clear()
            self._on_foot_scanner_active = False
            wake_damper = self._clear_onfoot_damper_locked(wake=False)
            self._boost_override_until = 0.0
        if wake_damper is not None:
            wake_damper.set()
        if was_open:
            self.commands.put('force_close')
            self.wake_event.set()

    def close_from_worker(self) -> None:
        """Sync closed state back to the hook gate after worker-initiated auto-close.

        Preserve ``_suppressed_vks`` so keys still physically held across an
        auto-closing activation (for example Space/Enter) keep having their OS
        auto-repeat KEY_DOWN and final KEY_UP swallowed until release.
        """
        with self._lock:
            self._open = False

    def _enqueue(self, command: str) -> None:
        self.commands.put(command)
        self.wake_event.set()

    def _is_toggle_vk(self, vk: int) -> bool:
        if vk == self._toggle_vk:
            return True
        return self._toggle_vk == VK_OEM_2 and vk == VK_DIVIDE

    def handle_key(self, vk: int, is_down: bool, *,
                   live_modifiers: tuple[bool, bool, bool] | None = None,
                   alt_sides: tuple[bool, bool] | None = None) -> bool:
        """Return True iff the key event should be consumed by the dashboard or flight hotkeys."""
        with self._lock:
            if vk in _VK_MODIFIERS:
                already_held = is_down and (vk in self._held_modifiers)
                if is_down:
                    self._held_modifiers.add(vk)
                else:
                    self._held_modifiers.discard(vk)
                if (
                    already_held
                    and vk == _VK_LSHIFT
                    and self._is_flight_repeat_active_locked()
                    and self._on_foot_scanner_active
                    and not self._open
                    and not self._in_game_blocked
                    and not self._text_input_blocked
                    and not (self._held_modifiers & (_VK_CTRL | _VK_ALT))
                    and not (live_modifiers is not None and (live_modifiers[0] or live_modifiers[1]))
                ):
                    self._flight_repeat_suppressed_count += 1
                    return True
                return False

            if not is_down:
                self._held_flight_repeat_vks.discard(vk)
                self._review_next_repeat_mono.pop(vk, None)
                self._map_step_next_repeat_mono.pop(vk, None)
                self._handle_onfoot_release_locked(vk)
                if vk in self._suppressed_vks:
                    self._suppressed_vks.discard(vk)
                    return True
                return False

            if live_modifiers is not None:
                alt_down, ctrl_down, shift_down = (bool(live_modifiers[0]), bool(live_modifiers[1]), bool(live_modifiers[2]))
            else:
                alt_down = bool(self._held_modifiers & _VK_ALT)
                ctrl_down = bool(self._held_modifiers & _VK_CTRL)
                shift_down = bool(self._held_modifiers & _VK_SHIFT)

            if alt_sides is not None:
                left_alt_down, right_alt_down = bool(alt_sides[0]), bool(alt_sides[1])
            else:
                left_alt_down = _VK_LEFT_ALT in self._held_modifiers
                right_alt_down = _VK_RIGHT_ALT in self._held_modifiers

            is_toggle = self._is_toggle_vk(vk)
            if is_toggle and vk in self._suppressed_vks:
                # Suppress OS key-repeat while the initial toggle press is still held.
                return True
            if is_toggle:
                self._toggle_attempts += 1

            if ctrl_down and self._handle_onfoot_ctrl_key_locked(vk, alt_down=alt_down, shift_down=shift_down):
                return True

            # Never interfere with Ctrl+Alt+* global hotkeys or arbitrary Ctrl chords.
            if ctrl_down:
                self._held_flight_repeat_vks.discard(vk)
                if is_toggle:
                    self._last_reject_reason = 'ctrl_down'
                return False

            if is_toggle:
                if alt_down != self._require_alt:
                    self._last_reject_reason = 'alt_mismatch'
                    return False
                if shift_down:
                    self._last_reject_reason = 'shift_down'
                    return False
                if not self._open and self._text_input_blocked:
                    self._last_reject_reason = 'text_input_blocked'
                    return False
                if not self._open and self._in_game_blocked:
                    self._last_reject_reason = 'not_in_game'
                    return False
                self._last_reject_reason = None
                self._open = not self._open
                if self._open:
                    self._flight_repeat_active = False
                    self._flight_repeat_clear_deadline = None
                    self._held_flight_repeat_vks.clear()
                    self._clear_onfoot_damper_locked()
                self._suppressed_vks.add(vk)
                self._enqueue('toggle')
                return True

            if not self._open:
                if vk == VK_ESCAPE and self._onfoot_damper_held:
                    self._clear_onfoot_damper_locked()
                if vk in self._suppressed_vks:
                    if vk in self._review_next_repeat_mono:
                        spec = REVIEW_CURSOR_VK_MAP.get(vk)
                        axis_ok = (
                            spec is not None
                            and (
                                (spec[1] == 'vertical' and self._review_v_active and self._review_v_repeat)
                                or (spec[1] == 'horizontal' and self._review_h_active and self._review_h_repeat)
                            )
                        )
                        if (axis_ok and left_alt_down and not right_alt_down
                                and not ctrl_down and not shift_down
                                and not self._in_game_blocked
                                and (not self._text_input_blocked or self._galaxy_map_active or self._map_ui_active)):
                            now = float(self._clock())
                            if now >= self._review_next_repeat_mono[vk]:
                                self._review_next_repeat_mono[vk] = now + self._review_repeat_interval_s
                                self._enqueue(f'hud:{spec[0]}')
                        else:
                            self._review_next_repeat_mono.pop(vk, None)
                    if vk in self._map_step_next_repeat_mono:
                        if (not alt_down and not ctrl_down and not shift_down
                                and not self._in_game_blocked
                                and self._galaxy_map_active
                                and self._map_canvas_active
                                and not self._map_focus_guard_active
                                and 0x41 <= vk <= 0x5A):
                            map_topic = GALAXY_MAP_PLAIN_HOTKEY_MAP.get(chr(vk).lower())
                            if map_topic in _GALAXY_MAP_REPEAT_TOPICS:
                                now = float(self._clock())
                                if now >= self._map_step_next_repeat_mono[vk]:
                                    self._map_step_next_repeat_mono[vk] = now + self._map_step_repeat_interval_s
                                    self._enqueue(f'hud:{map_topic}')
                        else:
                            self._map_step_next_repeat_mono.pop(vk, None)
                    # Suppress OS key-repeat for any still-held suppressed key
                    # (e.g. Space/Enter held across worker auto-close, Escape,
                    # damped on-foot arrow keys, Left Alt flight hotkeys, or blocked boost Tab).
                    return True
                if self._handle_onfoot_closed_key_locked(vk, alt_down=alt_down, ctrl_down=ctrl_down, shift_down=shift_down):
                    return True
                # MapUIApp sighted-order zone switch (Tab / Shift+Tab; Alt+Tab and Ctrl+Tab untouched).
                if (vk == VK_TAB and not alt_down and not ctrl_down
                        and not self._in_game_blocked and self._map_focus_tab_enabled):
                    self._suppressed_vks.add(vk)
                    self._map_select_armed = False
                    self._map_focus_block_up = False
                    self._map_focus_block_down = False
                    self._map_focus_block_right = False
                    self._enqueue('map_zone_prev' if shift_down else 'map_zone_next')
                    return True
                # MapUIApp edge boundary guard (fail-open after TTL or on opposite/panel-exit keys).
                if (not shift_down and not alt_down and not ctrl_down
                        and not self._in_game_blocked and self._map_focus_guard_active):
                    now_fg = float(self._clock())
                    if now_fg <= self._map_focus_guard_until_mono:
                        if vk in self._map_focus_up_vks:
                            if self._map_focus_block_up:
                                self._suppressed_vks.add(vk)
                                self._enqueue('map_edge_up')
                                return True
                            self._map_focus_block_down = False
                        elif vk in self._map_focus_down_vks:
                            if self._map_focus_block_down:
                                self._suppressed_vks.add(vk)
                                self._enqueue('map_edge_down')
                                return True
                            self._map_focus_block_up = False
                        elif vk in self._map_focus_right_vks:
                            if self._map_focus_block_right:
                                self._suppressed_vks.add(vk)
                                self._enqueue('map_edge_right')
                                return True
                            self._map_focus_block_up = False
                            self._map_focus_block_down = False
                            self._map_focus_block_right = False
                        elif vk in self._map_focus_left_vks or vk in self._map_focus_back_vks or vk in (VK_SPACE, VK_RETURN):
                            self._map_focus_block_up = False
                            self._map_focus_block_down = False
                            self._map_focus_block_right = False
                    else:
                        self._map_focus_guard_active = False
                        self._map_focus_block_up = False
                        self._map_focus_block_down = False
                        self._map_focus_block_right = False
                # Galaxy Map 3D keyboard navigator: 0ms disarm when player moves focus into panels/popups.
                if (
                    self._galaxy_map_active
                    and not alt_down
                    and not ctrl_down
                    and (
                        vk in _MAP_PANEL_NAV_VKS
                        or vk in self._map_focus_up_vks
                        or vk in self._map_focus_down_vks
                        or vk in self._map_focus_left_vks
                        or vk in self._map_focus_right_vks
                        or vk in self._map_focus_back_vks
                    )
                ):
                    self._map_select_armed = False
                # Space on the 3D map canvas triggers (or cancels) closed-loop reticle snap to current star.
                if (vk == VK_SPACE and not alt_down and not ctrl_down and not shift_down
                        and not self._in_game_blocked and self._galaxy_map_active
                        and (self._map_snap_running or (self._galaxy_map_select_active and self._map_select_armed))):
                    self._suppressed_vks.add(vk)
                    self._map_select_armed = False
                    self._enqueue('hud:map_select')
                    return True
                # Galaxy Map 3D keyboard navigator plain step keys (J/K, active map canvas only).
                if (not alt_down and not ctrl_down and not shift_down
                        and not self._in_game_blocked
                        and self._galaxy_map_active
                        and self._map_canvas_active
                        and not self._map_focus_guard_active
                        and 0x41 <= vk <= 0x5A):
                    step_topic = GALAXY_MAP_PLAIN_HOTKEY_MAP.get(chr(vk).lower())
                    if step_topic is not None:
                        self._suppressed_vks.add(vk)
                        if step_topic in _GALAXY_MAP_REPEAT_TOPICS:
                            self._map_step_next_repeat_mono[vk] = float(self._clock()) + self._map_step_repeat_interval_s
                        self._map_select_armed = True
                        self._enqueue(f'hud:{step_topic}')
                        return True
                # Galaxy Map 3D keyboard navigator action hotkeys (Left Alt + I/C/F/S/D/R, active map canvas only).
                if (left_alt_down and not right_alt_down and not shift_down
                        and not self._in_game_blocked
                        and self._galaxy_map_active
                        and self._map_canvas_active
                        and not self._map_focus_guard_active
                        and 0x41 <= vk <= 0x5A):
                    map_topic = GALAXY_MAP_HOTKEY_MAP.get(chr(vk).lower())
                    if map_topic is not None:
                        self._suppressed_vks.add(vk)
                        self._enqueue(f'hud:{map_topic}')
                        return True
                # One-stroke flight telemetry hotkeys (Left Alt + letter) and 4-way review cursor
                # (Left Alt + arrows; allowed on MapUIApp outside active text input).
                if (left_alt_down and not right_alt_down and not shift_down
                        and not self._in_game_blocked):
                    topic = None
                    if 0x41 <= vk <= 0x5A:
                        if not self._text_input_blocked:
                            topic = FLIGHT_HOTKEY_MAP.get(chr(vk).lower())
                    elif not self._text_input_blocked or self._galaxy_map_active or self._map_ui_active:
                        spec = REVIEW_CURSOR_VK_MAP.get(vk)
                        if spec is not None:
                            cand_topic, axis = spec
                            if axis == 'vertical' and self._review_v_active:
                                topic = cand_topic
                                if self._review_v_repeat:
                                    self._review_next_repeat_mono[vk] = (
                                        float(self._clock()) + self._review_repeat_interval_s
                                    )
                            elif axis == 'horizontal' and self._review_h_active:
                                topic = cand_topic
                                if self._galaxy_map_active:
                                    self._map_select_armed = True
                                if self._review_h_repeat:
                                    self._review_next_repeat_mono[vk] = (
                                        float(self._clock()) + self._review_repeat_interval_s
                                    )
                    if topic is not None:
                        self._suppressed_vks.add(vk)
                        self._enqueue(f'hud:{topic}')
                        return True
                # Tab boost misfire safety guard (near stations / landing gear deployed).
                if (not self._in_game_blocked and not self._text_input_blocked
                        and not alt_down and not ctrl_down and not shift_down
                        and self._boost_guard_enabled and self._boost_guard_active
                        and vk == self._boost_guard_vk):
                    now = float(self._clock())
                    if self._boost_override_until <= 0.0 or now > self._boost_override_until:
                        self._suppressed_vks.add(vk)
                        self._boost_override_until = (
                            now + self._boost_override_window_s if self._boost_override_window_s > 0.0 else 0.0
                        )
                        self._boost_guard_blocks += 1
                        self._enqueue('boost_guard_blocked')
                        return True
                    self._boost_override_until = 0.0
                    self._enqueue('boost_guard_override')
                    return False
                # Pure cockpit flight continuous-axis OS auto-repeat filter: pass initial
                # KEY_DOWN through to Elite Dangerous, swallow only subsequent OS repeat
                # KEY_DOWN events while the key remains physically held so NVDA speech
                # (e.g., turn countdowns) is not cancelled at 30 Hz.
                if (
                    self._is_flight_repeat_active_locked()
                    and not self._in_game_blocked
                    and not self._text_input_blocked
                    and not alt_down
                    and not ctrl_down
                    and (not shift_down or self._on_foot_scanner_active)
                    and vk in self._flight_axis_vks
                ):
                    if vk in self._held_flight_repeat_vks:
                        self._flight_repeat_suppressed_count += 1
                        return True
                    self._held_flight_repeat_vks.add(vk)
                return False

            if vk == VK_ESCAPE:
                self._open = False
                self._suppressed_vks.add(vk)
                self._enqueue('close')
                return True

            nav = {
                VK_UP: 'up',
                VK_DOWN: 'down',
                VK_LEFT: 'left',
                VK_RIGHT: 'right',
                VK_RETURN: 'activate',
                VK_SPACE: 'activate',
            }.get(vk)
            if nav is not None and not alt_down:
                if nav == 'activate' and vk in self._suppressed_vks:
                    return True
                self._suppressed_vks.add(vk)
                self._enqueue(nav)
                return True

            if 0x41 <= vk <= 0x5A and not alt_down:
                letter = chr(vk).lower()
                topic = QUICK_KEY_MAP.get(letter)
                if topic is not None:
                    self._suppressed_vks.add(vk)
                    self._enqueue(f'quick:{topic}')
                    return True
                # Consume other plain letters while modal dashboard is open so they
                # do not leak into ship controls accidentally.
                self._suppressed_vks.add(vk)
                return True

            return False
