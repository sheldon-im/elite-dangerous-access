"""Offline unit tests for pure manual on-foot steering, yaw tracking, and hotkey wiring."""
from __future__ import annotations

import unittest

from elite_access.dashboard_input_onfoot import ONFOOT_CTRL_HOTKEYS, VK_HOME
from elite_access.onfoot_beacon import OnFootChimeBeacon
from elite_access.onfoot_nav_solution import build_onfoot_nav_solution, estimate_onfoot_yaw_dps
from elite_access.onfoot_steering import (
    FINE_TURN_ACTION_MAP,
    OnFootYawTracker,
    compute_pose_yaw_deg,
    extract_onfoot_rotate_sensitivity,
    resolve_onfoot_repeat_vks,
    resolve_onfoot_walk_vks,
    resolve_onfoot_yaw_keys,
)
from elite_access.runtime.monitors_onfoot import OnFootMonitorsMixin
from native.hubs.humanoid_state.views import HumanoidStateSnapshot, OnFootPlayerPose, OnFootTarget


def _target(az_deg: float = 12.0, tid: str = 'vendor:1', dist_m: float = 15.0) -> OnFootTarget:
    return OnFootTarget(
        target_id=tid, category='vendor', kind='inter_astra', name='Ambrose',
        local_xyz=(0.0, 0.0, dist_m), distance_m=dist_m, azimuth_deg=az_deg,
    )


class OnFootManualSteeringTests(unittest.TestCase):
    def test_auto_steer_hotkey_removed_and_manual_fine_turn_preserved(self) -> None:
        self.assertNotIn(VK_HOME, ONFOOT_CTRL_HOTKEYS)
        self.assertIn('fine_turn_left', FINE_TURN_ACTION_MAP)
        self.assertIn('fine_turn_right', FINE_TURN_ACTION_MAP)
        self.assertIn('fine_pitch_up', FINE_TURN_ACTION_MAP)
        self.assertIn('fine_pitch_down', FINE_TURN_ACTION_MAP)

    def test_yaw_tracker_measures_speed_and_decays_recent_rate(self) -> None:
        now_ns = [1_000_000_000]
        tracker = OnFootYawTracker(clock_ns=lambda: now_ns[0])
        self.assertIsNone(tracker.measured_yaw_dps)
        self.assertEqual(tracker.recent_yaw_dps(), 0.0)

        tracker.update_heading(350.0)
        now_ns[0] += 200_000_000
        dps = tracker.update_heading(6.0)  # +16 deg in 0.20s = 80 deg/s across 360 wrap
        self.assertIsNotNone(dps)
        assert dps is not None
        self.assertAlmostEqual(dps, 80.0, delta=0.5)
        self.assertAlmostEqual(tracker.recent_yaw_dps(), 80.0, delta=0.5)
        self.assertEqual(tracker.status()['measured_yaw_dps'], tracker.measured_yaw_dps)

        # Past max_age_s returns 0.0 so fast polling relaxes back to idle cadence
        now_ns[0] += 400_000_000
        self.assertEqual(tracker.recent_yaw_dps(max_age_s=0.35), 0.0)

        tracker.reset()
        self.assertIsNone(tracker.measured_yaw_dps)

    def test_estimate_yaw_dps_uses_tracker_or_sensitivity(self) -> None:
        now_ns = [5_000_000_000]
        tracker = OnFootYawTracker(clock_ns=lambda: now_ns[0])
        bindings = {'confirmed': True, 'on_foot_mouse_look': {'rotate_sensitivity': 0.24}}
        self.assertAlmostEqual(extract_onfoot_rotate_sensitivity(bindings), 0.24, places=3)
        self.assertAlmostEqual(estimate_onfoot_yaw_dps(tracker, bindings), 46.8, delta=0.2)

        tracker.update_heading(10.0)
        now_ns[0] += 200_000_000
        tracker.update_heading(21.0)  # 55 deg/s
        self.assertAlmostEqual(estimate_onfoot_yaw_dps(tracker, bindings), 55.0, delta=0.5)

    def test_monitors_onfoot_uses_tier1_beacon_only_with_zero_auto_steer_state(self) -> None:
        class _Host(OnFootMonitorsMixin):
            def __init__(self) -> None:
                self.onfoot_beacon = OnFootChimeBeacon(start_thread=False, tier1_steering=False)
                self.onfoot_yaw_tracker = None
                self.state = {}

        host = _Host()
        snap = HumanoidStateSnapshot(
            on_foot=True, zone='concourse',
            pose=OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0)),
        )
        sol = build_onfoot_nav_solution(snap, tracked_target=_target(15.0), beacon_enabled=True)
        self.assertFalse(hasattr(sol, 'close_settle_eligible'))
        host._apply_onfoot_nav_solution(
            sol, host.onfoot_beacon, pose_fresh=True, allow_release_cue=True,
            forward_blocked=False, preferred_turn_sign=1, camera_yaw_deg=0.0, manual_turn_active=False,
        )
        self.assertTrue(host.onfoot_beacon._tier1_steering)
        self.assertNotIn('onfoot_align', host.state)
        host.onfoot_beacon.close()

    def test_binding_resolvers_and_pose_yaw(self) -> None:
        custom = {
            'confirmed': True,
            'actions_by_context': {
                'on_foot': {
                    'HumanoidRotateLeftButton': [{'device': 'Keyboard', 'key': 'Key_J', 'modifiers': []}],
                    'HumanoidRotateRightButton': [{'device': 'Keyboard', 'key': 'Key_L', 'modifiers': []}],
                    'HumanoidForwardButton': [{'device': 'Keyboard', 'key': 'Key_I', 'modifiers': []}],
                },
            },
        }
        self.assertEqual(resolve_onfoot_yaw_keys(custom)['yaw_left'], ('Key_J', ()))
        self.assertIn(ord('I'), resolve_onfoot_walk_vks(custom))
        self.assertIn(ord('J'), resolve_onfoot_repeat_vks(custom))
        pose = OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=(0.0, 0.0, -1.0), up=(0.0, 1.0, 0.0), forward=(1.0, 0.0, 0.0))
        self.assertAlmostEqual(compute_pose_yaw_deg(pose), 90.0, places=2)


if __name__ == '__main__':
    unittest.main()
