"""Offline unit tests for pure manual on-foot binding resolution, yaw tracking, and key gate."""
from __future__ import annotations

import unittest

from elite_access.dashboard import VK_LEFT, VK_OEM_2, VK_RIGHT, VK_UP
from elite_access.dashboard_input import DashboardKeyGate
from elite_access.dashboard_input_onfoot import VK_HOME
from elite_access.onfoot_align_assist import (
    OnFootYawTracker,
    compute_pose_yaw_deg,
    extract_onfoot_rotate_sensitivity,
    resolve_onfoot_move_vks,
    resolve_onfoot_turn_vk_map,
    resolve_onfoot_walk_vks,
    resolve_onfoot_yaw_keys,
)
from native.hubs.humanoid_state.views import OnFootPlayerPose


class OnFootManualCompatTests(unittest.TestCase):
    def test_binding_resolution_and_walk_vk_exclusion(self) -> None:
        custom = {
            'confirmed': True,
            'on_foot_mouse_look': {'rotate_sensitivity': 0.18},
            'actions_by_context': {
                'on_foot': {
                    'HumanoidRotateLeftButton': [{'device': 'Keyboard', 'key': 'Key_J', 'modifiers': []}],
                    'HumanoidRotateRightButton': [{'device': 'Keyboard', 'key': 'Key_L', 'modifiers': []}],
                    'HumanoidForwardButton': [{'device': 'Keyboard', 'key': 'Key_I', 'modifiers': []}],
                },
            },
        }
        yaw_keys = resolve_onfoot_yaw_keys(custom)
        self.assertEqual(yaw_keys['yaw_left'], ('Key_J', ()))
        self.assertEqual(yaw_keys['yaw_right'], ('Key_L', ()))
        self.assertAlmostEqual(extract_onfoot_rotate_sensitivity(custom), 0.18, places=3)

        walk_vks = resolve_onfoot_walk_vks(custom)
        self.assertIn(ord('I'), walk_vks)
        self.assertNotIn(ord('J'), walk_vks)
        self.assertNotIn(ord('L'), walk_vks)

        move_vks = resolve_onfoot_move_vks(None)
        self.assertIn(ord('W'), move_vks)
        vk_map = resolve_onfoot_turn_vk_map(None)
        self.assertEqual(vk_map[VK_LEFT], 'yaw_left')
        self.assertEqual(vk_map[VK_RIGHT], 'yaw_right')

        unconfirmed = {'confirmed': False, 'actions_by_context': custom['actions_by_context']}
        self.assertEqual(resolve_onfoot_yaw_keys(unconfirmed)['yaw_left'], ('Key_LeftArrow', ()))

    def test_plain_arrows_pass_through_to_game_and_ctrl_home_unclaimed(self) -> None:
        gate = DashboardKeyGate(toggle_vk=VK_OEM_2, require_alt=False)
        gate.configure(on_foot_scanner_active=True, in_game_blocked=False, text_input_blocked=False)

        # Plain arrow keys pass straight through to the game (no PWM damper intercept)
        self.assertFalse(gate.handle_key(VK_LEFT, True))
        self.assertFalse(gate.handle_key(VK_RIGHT, True))
        self.assertFalse(gate.handle_key(VK_UP, True))
        self.assertNotIn('onfoot_damper_active', gate.status())

        # Shift+Arrow remains player-triggered manual fine turn
        self.assertTrue(gate.handle_key(VK_LEFT, True, live_modifiers=(False, False, True)))
        self.assertEqual(gate.commands.get_nowait(), 'onfoot:fine_turn_left')

        # Ctrl+Home is no longer claimed by EDA
        self.assertFalse(gate.handle_key(VK_HOME, True, live_modifiers=(False, True, False)))

    def test_compat_reexports_yaw_tracker_and_pose_yaw(self) -> None:
        t = OnFootYawTracker()
        self.assertEqual(t.status(), {'measured_yaw_dps': None})
        pose = OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0))
        self.assertAlmostEqual(compute_pose_yaw_deg(pose), 0.0, places=2)


if __name__ == '__main__':
    unittest.main()
