"""Tests for DashboardKeyGate modal interception, safety guards, and WindowsInputObserver hook integration."""
from __future__ import annotations

import threading
import unittest

from elite_access.dashboard import (
    VK_DOWN, VK_ESCAPE, VK_LEFT, VK_OEM_2, VK_RETURN, VK_RIGHT, VK_SPACE, VK_UP,
)
from elite_access.dashboard_input import DashboardKeyGate


class DashboardKeyGateTests(unittest.TestCase):
    def test_closed_gate_forwards_all_keys_except_toggle(self):
        wake = threading.Event()
        gate = DashboardKeyGate(wake_event=wake, toggle_vk=VK_OEM_2, require_alt=False)
        # Ordinary game keys pass through when closed.
        self.assertFalse(gate.handle_key(ord('L'), True))
        self.assertFalse(gate.handle_key(ord('L'), False))
        self.assertFalse(gate.handle_key(VK_UP, True))
        self.assertFalse(gate.is_open)

        # Toggle '/' opens dashboard and consumes down+up.
        self.assertTrue(gate.handle_key(VK_OEM_2, True))
        self.assertTrue(gate.handle_key(VK_OEM_2, False))
        self.assertTrue(gate.is_open)
        self.assertTrue(wake.is_set())
        self.assertEqual(gate.commands.get_nowait(), 'toggle')

        # While open, arrows, Enter, Space, and quick letters are consumed.
        for vk, expected in ((VK_DOWN, 'down'), (VK_UP, 'up'), (VK_RIGHT, 'right'),
                             (VK_LEFT, 'left'), (VK_RETURN, 'activate'), (VK_SPACE, 'activate'),
                             (ord('F'), 'quick:fuel'), (ord('G'), 'quick:systems')):
            self.assertTrue(gate.handle_key(vk, True))
            self.assertTrue(gate.handle_key(vk, False))
            self.assertEqual(gate.commands.get_nowait(), expected)

        # Escape closes cleanly.
        self.assertTrue(gate.handle_key(VK_ESCAPE, True))
        self.assertTrue(gate.handle_key(VK_ESCAPE, False))
        self.assertFalse(gate.is_open)
        self.assertEqual(gate.commands.get_nowait(), 'close')
        # Subsequent keys pass straight through to the game again.
        self.assertFalse(gate.handle_key(VK_UP, True))

    def test_text_input_guard_and_alt_conflict_fallback(self):
        gate = DashboardKeyGate(toggle_vk=VK_OEM_2, require_alt=False)
        gate.configure(text_input_blocked=True)
        # In Comms/text input, bare '/' must pass through untouched.
        self.assertFalse(gate.handle_key(VK_OEM_2, True))
        self.assertFalse(gate.is_open)

        # On-foot fallback requires Alt+/.
        gate.configure(text_input_blocked=False, require_alt=True)
        self.assertFalse(gate.handle_key(VK_OEM_2, True))
        self.assertFalse(gate.is_open)
        self.assertFalse(gate.handle_key(0xA4, True))  # Left Alt down (modifier not consumed)
        self.assertTrue(gate.handle_key(VK_OEM_2, True))
        self.assertTrue(gate.is_open)
        self.assertFalse(gate.handle_key(0xA4, False))
        self.assertTrue(gate.handle_key(VK_OEM_2, False))

    def test_ctrl_chords_never_consumed_and_force_close_releases_cleanly(self):
        gate = DashboardKeyGate(toggle_vk=VK_OEM_2, require_alt=False)
        self.assertTrue(gate.handle_key(VK_OEM_2, True))
        self.assertTrue(gate.handle_key(VK_OEM_2, False))
        self.assertEqual(gate.commands.get_nowait(), 'toggle')
        # Ctrl+Alt+F12 emergency stop chord must never be consumed.
        self.assertFalse(gate.handle_key(0xA2, True))  # Left Ctrl
        self.assertFalse(gate.handle_key(0xA4, True))  # Left Alt
        self.assertFalse(gate.handle_key(0x7B, True))  # F12
        gate.force_close()
        self.assertFalse(gate.is_open)
        self.assertEqual(gate.commands.get_nowait(), 'force_close')

    def test_numpad_divide_and_live_modifiers_override_stale_held_state(self):
        from elite_access.dashboard_input import VK_DIVIDE
        from elite_access.windows import ED_SYNTHETIC_EXTRA_INFO, KEYS

        self.assertIn('Key_Insert', KEYS)
        self.assertIn('Key_Home', KEYS)
        self.assertIn('Key_Delete', KEYS)
        self.assertEqual(ED_SYNTHETIC_EXTRA_INFO, 0x45444143)

        gate = DashboardKeyGate()
        # Simulate a stale held Alt from a missed Alt-up before Alt+Tab.
        gate.handle_key(0xA4, True)
        # Live GetAsyncKeyState says no modifiers are currently held -> '/' still opens!
        self.assertTrue(gate.handle_key(VK_OEM_2, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.is_open)
        self.assertTrue(gate.handle_key(VK_OEM_2, False, live_modifiers=(False, False, False)))
        # Numpad '/' also toggles closed.
        self.assertTrue(gate.handle_key(VK_DIVIDE, True, live_modifiers=(False, False, False)))
        self.assertFalse(gate.is_open)
        st = gate.status()
        self.assertEqual(st['toggle_attempts'], 2)
        self.assertIsNone(st['last_reject_reason'])

    def test_left_alt_flight_hotkeys_outside_dashboard_and_right_alt_safety(self):
        wake = threading.Event()
        gate = DashboardKeyGate(wake_event=wake)

        # Left Alt + S/D/H/V trigger one-stroke HUD telemetry without opening modal dashboard.
        for key, expected in (('S', 'hud:speed'), ('D', 'hud:distance'),
                              ('H', 'hud:vitals'), ('V', 'hud:summary')):
            wake.clear()
            self.assertFalse(gate.handle_key(0xA4, True, live_modifiers=(True, False, False), alt_sides=(True, False)))
            self.assertTrue(gate.handle_key(ord(key), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
            self.assertTrue(gate.handle_key(ord(key), False, live_modifiers=(True, False, False), alt_sides=(True, False)))
            self.assertFalse(gate.handle_key(0xA4, False, live_modifiers=(False, False, False), alt_sides=(False, False)))
            self.assertFalse(gate.is_open)
            self.assertTrue(wake.is_set())
            self.assertEqual(gate.commands.get_nowait(), expected)

        # Left Alt + X is now bound to celestial_bypass flight hotkey (outside modal dashboard).
        wake.clear()
        self.assertFalse(gate.handle_key(0xA4, True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('X'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('X'), False, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(0xA4, False, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertFalse(gate.is_open)
        self.assertTrue(wake.is_set())
        self.assertEqual(gate.commands.get_nowait(), 'hud:celestial_bypass')

        # Right Alt (Korean Hangul/English key) + S must NEVER be consumed.
        self.assertFalse(gate.handle_key(ord('S'), True, live_modifiers=(True, False, False), alt_sides=(False, True)))
        # Ctrl + Left Alt + S, Shift + Left Alt + S, Left Alt + unmapped letter/Tab must pass through.
        self.assertFalse(gate.handle_key(ord('S'), True, live_modifiers=(True, True, False), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(ord('S'), True, live_modifiers=(True, False, True), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(ord('Q'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(0x09, True, live_modifiers=(True, False, False), alt_sides=(True, False)))

        # Comms text input guard also blocks Left Alt flight hotkeys.
        gate.configure(text_input_blocked=True)
        self.assertFalse(gate.handle_key(ord('S'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.commands.empty())

    def test_close_from_worker_swallows_held_activate_key_and_force_close_clears_state(self):
        gate = DashboardKeyGate(toggle_vk=VK_OEM_2, require_alt=False)
        self.assertTrue(gate.handle_key(VK_OEM_2, True))
        self.assertTrue(gate.handle_key(VK_OEM_2, False))
        self.assertEqual(gate.commands.get_nowait(), 'toggle')

        # Activate with Enter, then worker auto-closes before Enter is released.
        self.assertTrue(gate.handle_key(VK_RETURN, True))
        self.assertEqual(gate.commands.get_nowait(), 'activate')
        gate.close_from_worker()
        self.assertFalse(gate.is_open)

        # Held Enter OS repeat and KEY_UP stay swallowed until release.
        self.assertTrue(gate.handle_key(VK_RETURN, True))
        self.assertTrue(gate.commands.empty())
        self.assertTrue(gate.handle_key(VK_RETURN, False))
        # After release, Enter passes through to the game again.
        self.assertFalse(gate.handle_key(VK_RETURN, True))

        # Re-open, hold Space across close_from_worker(), then hook teardown via force_close()
        # clears any stale suppressed VKs cleanly.
        self.assertTrue(gate.handle_key(VK_OEM_2, True))
        self.assertTrue(gate.handle_key(VK_OEM_2, False))
        self.assertEqual(gate.commands.get_nowait(), 'toggle')
        self.assertTrue(gate.handle_key(VK_SPACE, True))
        self.assertEqual(gate.commands.get_nowait(), 'activate')
        gate.close_from_worker()
        gate.force_close()
        self.assertFalse(gate.handle_key(VK_SPACE, True))
        self.assertFalse(gate.handle_key(VK_SPACE, False))
        self.assertTrue(gate.commands.empty())

    def test_toggle_and_left_alt_hotkey_repeat_guard_in_alt_mode(self):
        gate = DashboardKeyGate(toggle_vk=VK_OEM_2, require_alt=True)
        # Hold Left Alt + '/' -> emits toggle once; releasing Alt while '/' stays held
        # still swallows '/' repeats instead of leaking bare '/'.
        self.assertFalse(gate.handle_key(0xA4, True))
        self.assertTrue(gate.handle_key(VK_OEM_2, True))
        self.assertTrue(gate.is_open)
        self.assertEqual(gate.commands.get_nowait(), 'toggle')
        self.assertFalse(gate.handle_key(0xA4, False))
        self.assertTrue(gate.handle_key(VK_OEM_2, True))
        self.assertTrue(gate.is_open)
        self.assertTrue(gate.commands.empty())
        self.assertTrue(gate.handle_key(VK_OEM_2, False))

        # Close via Escape; held Escape repeats stay swallowed too.
        self.assertTrue(gate.handle_key(VK_ESCAPE, True))
        self.assertFalse(gate.is_open)
        self.assertEqual(gate.commands.get_nowait(), 'close')
        self.assertTrue(gate.handle_key(VK_ESCAPE, True))
        self.assertTrue(gate.commands.empty())
        self.assertTrue(gate.handle_key(VK_ESCAPE, False))

        # Held Left Alt + S emits only one hud:speed until S is released.
        self.assertFalse(gate.handle_key(0xA4, True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('S'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('S'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertEqual(gate.commands.get_nowait(), 'hud:speed')
        self.assertTrue(gate.commands.empty())
        self.assertTrue(gate.handle_key(ord('S'), False, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(0xA4, False, live_modifiers=(False, False, False), alt_sides=(False, False)))


if __name__ == '__main__':
    unittest.main()
