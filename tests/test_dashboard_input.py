"""Unit tests for DashboardKeyGate Left Alt + L docking hotkey and Tab boost safety guard."""
from __future__ import annotations

import threading
import unittest

from elite_access.dashboard import VK_OEM_2, VK_RETURN, VK_SPACE
from elite_access.dashboard_input import (
    FLIGHT_HOTKEY_MAP,
    VK_DIVIDE,
    VK_TAB,
    DashboardKeyGate,
)


class DashboardInputBoostGuardAndDockingHotkeyTests(unittest.TestCase):
    def test_left_alt_l_docking_status_hotkey_and_right_alt_safety(self) -> None:
        self.assertEqual(FLIGHT_HOTKEY_MAP.get('l'), 'docking_status')
        wake = threading.Event()
        gate = DashboardKeyGate(wake_event=wake)

        # Left Alt + L triggers docking_status without opening modal dashboard.
        self.assertFalse(gate.handle_key(0xA4, True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('L'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('L'), False, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(0xA4, False, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertFalse(gate.is_open)
        self.assertTrue(wake.is_set())
        self.assertEqual(gate.commands.get_nowait(), 'hud:docking_status')

        # Right Alt + L, Ctrl + Left Alt + L, Shift + Left Alt + L, and bare L pass through.
        self.assertFalse(gate.handle_key(ord('L'), True, live_modifiers=(True, False, False), alt_sides=(False, True)))
        self.assertFalse(gate.handle_key(ord('L'), True, live_modifiers=(True, True, False), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(ord('L'), True, live_modifiers=(True, False, True), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(ord('L'), True, live_modifiers=(False, False, False), alt_sides=(False, False)))

        # Text input guard suppresses Left Alt + L.
        gate.configure(text_input_blocked=True)
        self.assertFalse(gate.handle_key(ord('L'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.commands.empty())

    def test_boost_guard_defaults_and_open_space_passthrough(self) -> None:
        clock = [100.0]
        gate = DashboardKeyGate(_clock=lambda: clock[0])
        st = gate.status()
        self.assertTrue(st['boost_guard_enabled'])
        self.assertFalse(st['boost_guard_active'])
        self.assertIsNone(st['boost_guard_reason'])
        self.assertEqual(st['boost_guard_vk'], VK_TAB)
        self.assertEqual(st['boost_guard_blocks'], 0)

        # Open space (active=False): Tab passes straight through.
        self.assertFalse(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertFalse(gate.handle_key(VK_TAB, False, live_modifiers=(False, False, False)))
        self.assertTrue(gate.commands.empty())
        self.assertEqual(gate.status()['boost_guard_blocks'], 0)

        # Active but disabled: Tab still passes straight through.
        gate.configure_boost_guard(enabled=False, active=True, reason='landing_gear_down')
        self.assertFalse(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertFalse(gate.handle_key(VK_TAB, False, live_modifiers=(False, False, False)))
        self.assertTrue(gate.commands.empty())
        self.assertEqual(gate.status()['boost_guard_blocks'], 0)

    def test_boost_guard_single_tap_block_and_double_tap_override_within_window(self) -> None:
        clock = [0.0]  # Also verifies deterministic clock starting at 0.0.
        wake = threading.Event()
        gate = DashboardKeyGate(wake_event=wake, _clock=lambda: clock[0])
        gate.configure_boost_guard(active=True, reason='landing_gear_down')

        st = gate.status()
        self.assertTrue(st['boost_guard_active'])
        self.assertEqual(st['boost_guard_reason'], 'landing_gear_down')

        # Tap 1 at t=0.0: suppressed (down + up), arms 1.5s override window.
        self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_TAB, False, live_modifiers=(False, False, False)))
        self.assertTrue(wake.is_set())
        self.assertEqual(gate.commands.get_nowait(), 'boost_guard_blocked')
        self.assertEqual(gate.status()['boost_guard_blocks'], 1)

        # Tap 2 at t=0.8 (within 1.5s): allowed through to game and disarms override.
        wake.clear()
        clock[0] = 0.8
        self.assertFalse(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertFalse(gate.handle_key(VK_TAB, False, live_modifiers=(False, False, False)))
        self.assertTrue(wake.is_set())
        self.assertEqual(gate.commands.get_nowait(), 'boost_guard_override')
        self.assertEqual(gate.status()['boost_guard_blocks'], 1)

        # Tap 3 at t=1.0 (override already consumed): blocked again.
        clock[0] = 1.0
        self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_TAB, False, live_modifiers=(False, False, False)))
        self.assertEqual(gate.commands.get_nowait(), 'boost_guard_blocked')
        self.assertEqual(gate.status()['boost_guard_blocks'], 2)

    def test_boost_guard_os_autorepeat_does_not_trigger_override(self) -> None:
        clock = [10.0]
        gate = DashboardKeyGate(_clock=lambda: clock[0])
        gate.configure_boost_guard(active=True, reason='station_proximity')

        # Initial accidental press held down.
        self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertEqual(gate.commands.get_nowait(), 'boost_guard_blocked')

        # Windows OS key-repeat KEY_DOWN while Tab is still held must stay suppressed.
        clock[0] = 10.5
        self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.commands.empty())
        self.assertEqual(gate.status()['boost_guard_blocks'], 1)

        # User releases Tab (KEY_UP consumed), then intentionally double-taps within 1.5s.
        clock[0] = 10.7
        self.assertTrue(gate.handle_key(VK_TAB, False, live_modifiers=(False, False, False)))
        clock[0] = 11.0
        self.assertFalse(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertFalse(gate.handle_key(VK_TAB, False, live_modifiers=(False, False, False)))
        self.assertEqual(gate.commands.get_nowait(), 'boost_guard_override')

    def test_boost_guard_expired_override_reblocks(self) -> None:
        clock = [50.0]
        gate = DashboardKeyGate(_clock=lambda: clock[0])
        gate.configure_boost_guard(active=True, reason='docking_pad', override_window_s=1.5)

        self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_TAB, False, live_modifiers=(False, False, False)))
        self.assertEqual(gate.commands.get_nowait(), 'boost_guard_blocked')

        # Advance strictly past the 1.5s override window.
        clock[0] = 51.51
        self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_TAB, False, live_modifiers=(False, False, False)))
        self.assertEqual(gate.commands.get_nowait(), 'boost_guard_blocked')
        self.assertEqual(gate.status()['boost_guard_blocks'], 2)

    def test_boost_guard_resets_override_on_deactivate_and_force_close(self) -> None:
        clock = [20.0]
        gate = DashboardKeyGate(_clock=lambda: clock[0])
        gate.configure_boost_guard(active=True, reason='landing_gear_down')

        # Arm override window, then deactivate -> re-activate within window.
        self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_TAB, False, live_modifiers=(False, False, False)))
        self.assertEqual(gate.commands.get_nowait(), 'boost_guard_blocked')

        gate.configure_boost_guard(active=False)
        self.assertFalse(gate.status()['boost_guard_active'])
        self.assertIsNone(gate.status()['boost_guard_reason'])

        clock[0] = 20.3
        gate.configure_boost_guard(active=True, reason='station_proximity')
        self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_TAB, False, live_modifiers=(False, False, False)))
        self.assertEqual(gate.commands.get_nowait(), 'boost_guard_blocked')

        # Arm override again, then force_close() resets window.
        clock[0] = 20.6
        gate.force_close()
        self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_TAB, False, live_modifiers=(False, False, False)))
        self.assertEqual(gate.commands.get_nowait(), 'boost_guard_blocked')
        self.assertEqual(gate.status()['boost_guard_blocks'], 3)

    def test_boost_guard_modifier_text_dashboard_bypass_and_custom_vk(self) -> None:
        clock = [30.0]
        gate = DashboardKeyGate(_clock=lambda: clock[0])
        gate.configure_boost_guard(active=True, reason='landing_gear_down')

        # Alt+Tab, Ctrl+Tab, Shift+Tab are never blocked.
        self.assertFalse(gate.handle_key(VK_TAB, True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(VK_TAB, True, live_modifiers=(False, True, False)))
        self.assertFalse(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, True)))
        self.assertTrue(gate.commands.empty())

        # Text input guard bypasses boost guard.
        gate.configure(text_input_blocked=True)
        self.assertFalse(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        gate.configure(text_input_blocked=False)

        # Open dashboard does not fire boost guard.
        self.assertTrue(gate.handle_key(VK_OEM_2, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_OEM_2, False, live_modifiers=(False, False, False)))
        self.assertEqual(gate.commands.get_nowait(), 'toggle')
        self.assertFalse(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.commands.empty())
        gate.close_from_worker()

        # Custom boost VK is respected.
        gate.configure_boost_guard(boost_vk=0x42)  # 'B'
        self.assertEqual(gate.status()['boost_guard_vk'], 0x42)
        self.assertFalse(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(0x42, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(0x42, False, live_modifiers=(False, False, False)))
        self.assertEqual(gate.commands.get_nowait(), 'boost_guard_blocked')

    def test_left_alt_t_combat_status_hotkey(self):
        gate = DashboardKeyGate()
        self.assertTrue(gate.handle_key(ord('T'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('T'), False, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertEqual(gate.commands.get_nowait(), 'hud:combat_status')

    def test_left_alt_flight_hotkey_suppresses_os_autorepeat_until_release(self) -> None:
        gate = DashboardKeyGate()
        # Initial Left Alt + L emits once.
        self.assertFalse(gate.handle_key(0xA4, True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('L'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertEqual(gate.commands.get_nowait(), 'hud:docking_status')

        # OS key-repeat while still held (with or without Left Alt) is swallowed without extra commands.
        self.assertTrue(gate.handle_key(ord('L'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('L'), True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertTrue(gate.commands.empty())

        # Final KEY_UP is consumed and clears suppression.
        self.assertTrue(gate.handle_key(ord('L'), False, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(0xA4, False, live_modifiers=(False, False, False), alt_sides=(False, False)))

        # Next fresh press works normally: bare L passes through, Left Alt + L emits once again.
        self.assertFalse(gate.handle_key(ord('L'), True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertTrue(gate.handle_key(ord('L'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('L'), False, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertEqual(gate.commands.get_nowait(), 'hud:docking_status')
        self.assertTrue(gate.commands.empty())

    def test_close_from_worker_preserves_suppressed_space_and_enter_until_release(self) -> None:
        for vk in (VK_SPACE, VK_RETURN):
            with self.subTest(vk=vk):
                gate = DashboardKeyGate()
                self.assertTrue(gate.handle_key(VK_OEM_2, True, live_modifiers=(False, False, False)))
                self.assertTrue(gate.handle_key(VK_OEM_2, False, live_modifiers=(False, False, False)))
                self.assertEqual(gate.commands.get_nowait(), 'toggle')
                self.assertTrue(gate.is_open)

                # Player presses Space/Enter to trigger a close-after panel action.
                self.assertTrue(gate.handle_key(vk, True, live_modifiers=(False, False, False)))
                self.assertEqual(gate.commands.get_nowait(), 'activate')

                # Even if an OS repeat arrives before worker auto-close, do not double-activate.
                self.assertTrue(gate.handle_key(vk, True, live_modifiers=(False, False, False)))
                self.assertTrue(gate.commands.empty())

                # Worker auto-closes dashboard while key is still physically held.
                gate.close_from_worker()
                self.assertFalse(gate.is_open)

                # OS auto-repeat KEY_DOWN and final KEY_UP must still be swallowed.
                self.assertTrue(gate.handle_key(vk, True, live_modifiers=(False, False, False)))
                self.assertTrue(gate.handle_key(vk, True, live_modifiers=(False, False, False)))
                self.assertTrue(gate.commands.empty())
                self.assertTrue(gate.handle_key(vk, False, live_modifiers=(False, False, False)))

                # Once released, subsequent Space/Enter presses pass cleanly through to the game.
                self.assertFalse(gate.handle_key(vk, True, live_modifiers=(False, False, False)))
                self.assertFalse(gate.handle_key(vk, False, live_modifiers=(False, False, False)))
                self.assertTrue(gate.commands.empty())

    def test_left_alt_x_celestial_bypass_in_flight_hotkey_map(self) -> None:
        from elite_access.dashboard_input import FLIGHT_HOTKEY_MAP

        self.assertEqual(FLIGHT_HOTKEY_MAP.get('x'), 'celestial_bypass')
        gate = DashboardKeyGate()
        self.assertFalse(gate.handle_key(0xA4, True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('X'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('X'), False, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(0xA4, False, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertEqual(gate.commands.get_nowait(), 'hud:celestial_bypass')

    def test_toggle_slash_and_numpad_divide_suppress_os_autorepeat(self) -> None:
        for toggle_vk in (VK_OEM_2, VK_DIVIDE):
            with self.subTest(toggle_vk=toggle_vk):
                gate = DashboardKeyGate(toggle_vk=VK_OEM_2, require_alt=False)
                self.assertTrue(gate.handle_key(toggle_vk, True, live_modifiers=(False, False, False)))
                self.assertTrue(gate.is_open)
                self.assertEqual(gate.commands.get_nowait(), 'toggle')

                # Held OS repeats must stay swallowed without toggling back closed or inflating attempts.
                self.assertTrue(gate.handle_key(toggle_vk, True, live_modifiers=(False, False, False)))
                self.assertTrue(gate.handle_key(toggle_vk, True, live_modifiers=(False, False, False)))
                self.assertTrue(gate.is_open)
                self.assertTrue(gate.commands.empty())
                self.assertEqual(gate.status()['toggle_attempts'], 1)

                # Release clears suppression; next press cleanly toggles closed.
                self.assertTrue(gate.handle_key(toggle_vk, False, live_modifiers=(False, False, False)))
                self.assertTrue(gate.handle_key(toggle_vk, True, live_modifiers=(False, False, False)))
                self.assertFalse(gate.is_open)
                self.assertEqual(gate.commands.get_nowait(), 'toggle')
                self.assertEqual(gate.status()['toggle_attempts'], 2)
                self.assertTrue(gate.handle_key(toggle_vk, True, live_modifiers=(False, False, False)))
                self.assertFalse(gate.is_open)
                self.assertTrue(gate.commands.empty())
                self.assertTrue(gate.handle_key(toggle_vk, False, live_modifiers=(False, False, False)))

    def test_onfoot_lshift_sprint_and_look_arrows_repeat_blocked_and_debounce_vs_hard_exit(self) -> None:
        from elite_access.dashboard import VK_LEFT, VK_RIGHT, VK_UP, VK_DOWN
        from elite_access.onfoot_steering import resolve_onfoot_repeat_vks

        clock = [10.0]
        gate = DashboardKeyGate(_clock=lambda: clock[0])
        gate.configure(on_foot_scanner_active=True)
        gate.configure_flight_repeat_filter(active=True, axis_vks=resolve_onfoot_repeat_vks(None))

        # 1. LeftShift (0xA0) sprint: initial KEY_DOWN and final KEY_UP pass untouched; 30Hz repeats blocked!
        self.assertFalse(gate.handle_key(0xA0, True))
        self.assertTrue(gate.handle_key(0xA0, True))
        self.assertTrue(gate.handle_key(0xA0, True))
        # Turning with look arrows while sprinting also passes initial KEY_DOWN + KEY_UP & blocks repeats!
        self.assertFalse(gate.handle_key(VK_LEFT, True, live_modifiers=(False, False, True)))
        self.assertTrue(gate.handle_key(VK_LEFT, True, live_modifiers=(False, False, True)))
        self.assertFalse(gate.handle_key(VK_LEFT, False, live_modifiers=(False, False, True)))
        self.assertFalse(gate.handle_key(0xA0, False))

        # Plain look arrows (Up/Down/Right) pass initial KEY_DOWN & KEY_UP and swallow 30Hz repeats
        for vk in (VK_RIGHT, VK_UP, VK_DOWN):
            self.assertFalse(gate.handle_key(vk, True, live_modifiers=(False, False, False)))
            self.assertTrue(gate.handle_key(vk, True, live_modifiers=(False, False, False)))
            self.assertFalse(gate.handle_key(vk, False, live_modifiers=(False, False, False)))

        # 2. Transient 1-frame False sync with debounce_s=0.150 keeps repeat filter active (< 150ms)
        gate.configure_flight_repeat_filter(active=False, debounce_s=0.150)
        self.assertTrue(gate.status()['flight_repeat_active'])
        clock[0] += 0.100
        self.assertTrue(gate.status()['flight_repeat_active'])
        # Recovering True before 150ms resets deadline seamlessly
        gate.configure_flight_repeat_filter(active=True)
        self.assertTrue(gate.status()['flight_repeat_active'])
        # If False persists >= 150ms, filter clears cleanly
        gate.configure_flight_repeat_filter(active=False, debounce_s=0.150)
        clock[0] += 0.151
        self.assertFalse(gate.status()['flight_repeat_active'])

        # 3. Hard exits (dash_open, text_input_blocked, not in_game, force_close) clear at 0 ms!
        for exit_fn in (
            lambda g: g.handle_key(VK_OEM_2, True, live_modifiers=(False, False, False)),
            lambda g: g.configure(text_input_blocked=True),
            lambda g: g.configure(in_game_blocked=True),
            lambda g: g.force_close(),
        ):
            g = DashboardKeyGate(_clock=lambda: clock[0])
            g.configure(on_foot_scanner_active=True)
            g.configure_flight_repeat_filter(active=True, axis_vks=resolve_onfoot_repeat_vks(None))
            g.configure_flight_repeat_filter(active=False, debounce_s=0.150)
            self.assertTrue(g.status()['flight_repeat_active'])
            exit_fn(g)
            self.assertFalse(g.status()['flight_repeat_active'])


if __name__ == '__main__':
    unittest.main()
