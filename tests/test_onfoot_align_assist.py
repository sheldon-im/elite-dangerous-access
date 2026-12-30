"""Offline unit tests for Odyssey on-foot magnetic yaw fine-alignment assist."""
from __future__ import annotations

import unittest

from elite_access.dashboard import VK_ESCAPE, VK_LEFT, VK_OEM_2, VK_RIGHT, VK_UP
from elite_access.dashboard_input import DashboardKeyGate
from elite_access.input_observation import InputEpochGate
from elite_access.onfoot_align_assist import (
    DAMPER_GAP_S,
    DAMPER_HOLD_INIT_YAW_S,
    DAMPER_HOLD_MAX_YAW_S,
    DAMPER_HOLD_MIN_YAW_S,
    DAMPER_PULSE_PITCH_S,
    DAMPER_PULSE_YAW_S,
    ONFOOT_CAPTURE_CONE_DEG,
    ONFOOT_PULSE_MAX_S,
    ONFOOT_PULSE_MIN_S,
    ONFOOT_SETTLE_DEADZONE_DEG,
    OnFootAlignAssist,
    compute_damper_pulse_timing,
    compute_onfoot_align_pulse,
    compute_pose_yaw_deg,
    resolve_onfoot_move_vks,
    resolve_onfoot_turn_vk_map,
    resolve_onfoot_walk_vks,
    resolve_onfoot_yaw_keys,
)
from native.hubs.humanoid_state.views import OnFootPlayerPose, OnFootTarget


def _target(az_deg: float, tid: str = 'ship:own') -> OnFootTarget:
    return OnFootTarget(
        target_id=tid,
        category='ship',
        kind='ship_boarding',
        name='Ship',
        local_xyz=(0.0, 0.0, 15.0),
        distance_m=15.0,
        azimuth_deg=az_deg,
    )


class OnFootAlignAssistTests(unittest.TestCase):
    def test_pulse_decision_deadzone_capture_cone_and_proportional_bounds(self) -> None:
        # Deadzone -> no pulse
        self.assertIsNone(compute_onfoot_align_pulse(0.0))
        self.assertIsNone(compute_onfoot_align_pulse(ONFOOT_SETTLE_DEADZONE_DEG - 0.1))
        self.assertIsNone(compute_onfoot_align_pulse(-(ONFOOT_SETTLE_DEADZONE_DEG - 0.1)))

        # Outside +-32 deg capture cone -> never hijacks large turns
        self.assertIsNone(compute_onfoot_align_pulse(ONFOOT_CAPTURE_CONE_DEG + 1.0))
        self.assertIsNone(compute_onfoot_align_pulse(-(ONFOOT_CAPTURE_CONE_DEG + 5.0)))
        self.assertIsNone(compute_onfoot_align_pulse(170.0))

        # Positive azimuth (target on right) -> yaw_right; negative -> yaw_left
        axis_r, dur_r = compute_onfoot_align_pulse(18.0)
        self.assertEqual(axis_r, 'yaw_right')
        self.assertGreaterEqual(dur_r, ONFOOT_PULSE_MIN_S)
        self.assertLessEqual(dur_r, ONFOOT_PULSE_MAX_S)

        axis_l, dur_l = compute_onfoot_align_pulse(-28.0)
        self.assertEqual(axis_l, 'yaw_left')
        self.assertGreater(dur_l, dur_r)
        self.assertLessEqual(dur_l, ONFOOT_PULSE_MAX_S)

        # Tiny drift near edge of deadzone stays within conservative calibrated bounds
        axis_s, dur_s = compute_onfoot_align_pulse(4.0)
        self.assertEqual(axis_s, 'yaw_right')
        self.assertGreaterEqual(dur_s, ONFOOT_PULSE_MIN_S)
        self.assertLess(dur_s, dur_r)

    def test_binding_resolution_and_walk_vk_exclusion(self) -> None:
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
        yaw_keys = resolve_onfoot_yaw_keys(custom)
        self.assertEqual(yaw_keys['yaw_left'], ('Key_J', ()))
        self.assertEqual(yaw_keys['yaw_right'], ('Key_L', ()))

        walk_vks = resolve_onfoot_walk_vks(custom)
        self.assertIn(ord('I'), walk_vks)
        self.assertNotIn(ord('J'), walk_vks)
        self.assertNotIn(ord('L'), walk_vks)

        # Unconfirmed bindings fall back safely to default Left/RightArrow and W
        unconfirmed = {'confirmed': False, 'actions_by_context': custom['actions_by_context']}
        self.assertEqual(resolve_onfoot_yaw_keys(unconfirmed)['yaw_left'], ('Key_LeftArrow', ()))
        self.assertIn(ord('W'), resolve_onfoot_walk_vks(unconfirmed))

    def test_align_assist_safety_gates_human_yield_and_stall_backoff(self) -> None:
        now_ns = [10_000_000_000]
        sent: list[tuple[str, tuple[str, ...], float]] = []
        human_state = [False, 0]

        def _send(key: str, mods: tuple[str, ...], dur: float) -> bool:
            sent.append((key, mods, dur))
            return True

        assist = OnFootAlignAssist(
            key_sender=_send,
            human_input_probe=lambda: (human_state[0], human_state[1]),
            clock_ns=lambda: now_ns[0],
            start_thread=False,
        )
        assist.set_enabled(True)
        assist.update_context(foreground=True, menu_open=False, dashboard_open=False, interact_ready=False)
        assist.update_target(_target(16.0))

        # 1. Human steering key held -> immediate yield
        human_state[0] = True
        self.assertIsNone(assist.step_once())
        self.assertEqual(len(sent), 0)

        # 2. Key just released 50ms ago (< 140ms idle delay) -> still yields
        human_state[0] = False
        human_state[1] = now_ns[0] - 50_000_000
        self.assertIsNone(assist.step_once())

        # 3. After 150ms idle -> sends conservative yaw_right micro-pulse & marks recently_pulsed
        now_ns[0] += 110_000_000
        assist.update_target(_target(16.0))
        res = assist.step_once()
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res[0], 'yaw_right')
        self.assertEqual(sent[-1][0], 'Key_RightArrow')
        self.assertTrue(assist.recently_pulsed(0.25))

        # 4. [E] interact hotspot locked -> MUST NOT shift camera!
        now_ns[0] += 150_000_000
        assist.update_context(interact_ready=True)
        assist.update_target(_target(12.0))
        self.assertIsNone(assist.step_once())

        # 5. Menu open or NVDA speech pause -> MUST NOT send synthetic keys!
        assist.update_context(interact_ready=False, menu_open=True)
        self.assertIsNone(assist.step_once())
        assist.update_context(menu_open=False)
        assist.pause_for_speech('Beacon tracking: Hangar elevator 1')
        self.assertIsNone(assist.step_once())

        # 6. After extended speech window (> 4.5s) clears, stall backoff triggers after 4 non-improving pulses
        now_ns[0] += 5_000_000_000
        for _ in range(4):
            assist.update_target(_target(14.0))
            assist.step_once()
            now_ns[0] += 120_000_000
        assist.update_target(_target(14.0))
        self.assertIsNone(assist.step_once())
        self.assertTrue(assist.status()['backing_off'])
        assist.close()

    def test_input_epoch_gate_walk_w_exempt_while_turn_keys_yield(self) -> None:
        now_ns = [1_000_000_000]
        gate = InputEpochGate('ctx', 'handle', clock_ns=lambda: now_ns[0])
        gate.bind()
        gate.foreground(True, neutral=True)
        gate.set_onfoot_walk_vks(resolve_onfoot_walk_vks(None))

        # Holding forward walk W does NOT mark non-walk steering held
        now_ns[0] += 10_000_000
        gate.event(ord('W'), True)
        held, last_ns = gate.onfoot_steer_input_state()
        self.assertFalse(held)
        self.assertEqual(last_ns, -1)

        # Pressing LeftArrow while holding W immediately marks steering held
        now_ns[0] += 20_000_000
        gate.event(0x25, True)
        held2, last_ns2 = gate.onfoot_steer_input_state()
        self.assertTrue(held2)
        self.assertEqual(last_ns2, now_ns[0])

        # Releasing LeftArrow while still holding W clears steering held and stamps release time
        now_ns[0] += 30_000_000
        gate.event(0x25, False)
        held3, last_ns3 = gate.onfoot_steer_input_state()
        self.assertFalse(held3)
        self.assertEqual(last_ns3, now_ns[0])

    def test_plain_arrow_damper_tap_hold_duty_cycle_shift_bypass_and_safety(self) -> None:
        now_s = [50.0]
        sent: list[tuple[str, tuple[str, ...], float]] = []

        def _send(key: str, mods: tuple[str, ...], dur: float) -> bool:
            sent.append((key, mods, dur))
            now_s[0] += dur
            return True

        gate = DashboardKeyGate(_clock=lambda: now_s[0])
        assist = OnFootAlignAssist(
            key_sender=_send,
            damper_probe=gate.consume_onfoot_damper_state,
            clock_ns=lambda: int(now_s[0] * 1_000_000_000),
            start_thread=False,
        )
        gate.configure(on_foot_scanner_active=True)
        gate.configure_onfoot_turn_damper(
            active=True,
            vk_to_axis=resolve_onfoot_turn_vk_map(None),
            wake_event=assist.damper_wake,
        )
        assist.set_damper_enabled(True)
        assist.set_enabled(True)
        assist.update_context(foreground=True, menu_open=False, dashboard_open=False, interact_ready=False)
        assist.update_target(_target(20.0))

        # 1. Shift + LeftArrow bypasses damper for fast native spin
        self.assertFalse(gate.handle_key(VK_LEFT, True, live_modifiers=(False, False, True)))
        self.assertFalse(gate.handle_key(VK_LEFT, False))

        # 2. Quick short tap (down + immediate up before step) still emits exactly 1 crisp 24ms pulse
        self.assertTrue(gate.handle_key(VK_LEFT, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_LEFT, False))
        r1 = assist.step_once()
        self.assertEqual(r1, ('damper:yaw_left', DAMPER_PULSE_YAW_S))
        self.assertEqual(sent[-1], ('Key_LeftArrow', (), DAMPER_PULSE_YAW_S))
        # Manual damper pulse must NOT trigger magnetic auto-pulse guard (allows A6 release ping!)
        self.assertFalse(assist.recently_pulsed(0.25))
        # Second step right after tap emits nothing (key is already up & within idle delay)
        self.assertIsNone(assist.step_once())

        # 3. Sustained hold stays at calm constant speed (tap 34ms -> governed hold 46ms/66ms, never surging!)
        now_s[0] += 0.25
        self.assertTrue(gate.handle_key(VK_RIGHT, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_RIGHT, True, live_modifiers=(False, False, False)))  # OS repeat
        self.assertEqual(assist.step_once(), ('damper:yaw_right', DAMPER_PULSE_YAW_S))
        now_s[0] += DAMPER_GAP_S * 0.5
        self.assertIsNone(assist.step_once())  # OFF gap
        now_s[0] += DAMPER_GAP_S * 0.6
        self.assertEqual(assist.step_once(), ('damper:yaw_right', DAMPER_HOLD_INIT_YAW_S))
        now_s[0] += DAMPER_GAP_S + 0.005
        self.assertEqual(assist.step_once(), ('damper:yaw_right', DAMPER_HOLD_INIT_YAW_S))

        # 3b. Closed-loop heading governor: if live turn speed measures ~100 deg/s (>52), slows down automatically!
        assist.update_heading(355.0)
        now_s[0] += 0.20
        assist.update_heading(15.0)  # +20 deg across 360 wrap in 0.20s = 100 deg/s!
        st_fast = assist.status()
        self.assertAlmostEqual(st_fast['measured_yaw_dps'], 100.0, delta=0.5)
        self.assertLess(st_fast['tuned_pulse_ms'], DAMPER_HOLD_INIT_YAW_S * 1000.0)
        self.assertGreater(st_fast['tuned_gap_ms'], DAMPER_GAP_S * 1000.0)

        # Next hold pulse uses the slowed-down pulse (< 46ms, strictly bounded >= 32ms and <= 68ms)
        now_s[0] += 0.15
        res_slowed = assist.step_once()
        self.assertIsNotNone(res_slowed)
        assert res_slowed is not None
        self.assertEqual(res_slowed[0], 'damper:yaw_right')
        self.assertGreaterEqual(res_slowed[1], DAMPER_HOLD_MIN_YAW_S)
        self.assertLess(res_slowed[1], DAMPER_HOLD_INIT_YAW_S)

        # 4. Physical release stops damper immediately & resets hold streak; after 0.16s idle, magnetic settle runs
        self.assertTrue(gate.handle_key(VK_RIGHT, False))
        self.assertIsNone(assist.step_once())
        now_s[0] += 0.20
        assist.update_target(_target(18.0))
        r_auto = assist.step_once()
        self.assertIsNotNone(r_auto)
        assert r_auto is not None
        self.assertEqual(r_auto[0], 'yaw_right')
        self.assertTrue(assist.recently_pulsed(0.25))
        self.assertEqual(assist.status()['manual_pulse_count'], 5)
        self.assertEqual(assist.status()['pulse_count'], 1)

        # Next fresh tap after release starts back at crisp tap; pitch ceiling also strictly bounded
        self.assertTrue(gate.handle_key(VK_LEFT, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_LEFT, False))
        self.assertEqual(assist.step_once(), ('damper:yaw_left', DAMPER_PULSE_YAW_S))
        self.assertEqual(compute_damper_pulse_timing('pitch_up', 0)[0], DAMPER_PULSE_PITCH_S)
        self.assertLessEqual(compute_damper_pulse_timing('yaw_left', 5, tuned_yaw_pulse_s=0.50)[0], DAMPER_HOLD_MAX_YAW_S)

        # Indoor pose yaw computation (heading_deg=None on tilted Coriolis station) tracks exact +30 deg turn
        import math
        bu = (0.5, math.sqrt(3.0) / 2.0, 0.0)
        bf = (0.0, 0.0, 1.0)
        br = (bu[1] * bf[2] - bu[2] * bf[1], bu[2] * bf[0] - bu[0] * bf[2], bu[0] * bf[1] - bu[1] * bf[0])
        yr = math.radians(30.0)
        bf30 = tuple(math.cos(yr) * bf[i] + math.sin(yr) * br[i] for i in range(3))
        p0 = OnFootPlayerPose(world_pos=(0, 0, 0), right=br, up=bu, forward=bf, heading_deg=None)
        p30 = OnFootPlayerPose(world_pos=(0, 0, 0), right=br, up=bu, forward=bf30, heading_deg=None)
        y0 = compute_pose_yaw_deg(p0)
        y30 = compute_pose_yaw_deg(p30)
        self.assertIsNotNone(y0)
        self.assertIsNotNone(y30)
        assert y0 is not None and y30 is not None
        diff = ((y30 - y0 + 180.0) % 360.0) - 180.0
        self.assertAlmostEqual(diff, 30.0, delta=0.1)

        # 5. Escape / dashboard open / force_close immediately clears held damper keys (never stuck)
        self.assertTrue(gate.handle_key(VK_LEFT, True, live_modifiers=(False, False, False)))
        self.assertFalse(gate.handle_key(VK_ESCAPE, True, live_modifiers=(False, False, False)))
        held_after_esc, tap_after_esc, _ = gate.consume_onfoot_damper_state()
        self.assertIsNone(held_after_esc)
        self.assertIsNone(tap_after_esc)
        self.assertTrue(gate.handle_key(VK_LEFT, False))

        self.assertTrue(gate.handle_key(VK_LEFT, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_OEM_2, True, live_modifiers=(False, False, False)))  # open '/'
        held_after_dash, _, _ = gate.consume_onfoot_damper_state()
        self.assertIsNone(held_after_dash)
        gate.force_close()

        # 6. Custom binding where UpArrow is Forward Walk excludes VK_UP from turn damper map
        arrow_walk_binds = {
            'confirmed': True,
            'actions_by_context': {
                'on_foot': {
                    'HumanoidForwardButton': [{'device': 'Keyboard', 'key': 'Key_UpArrow', 'modifiers': []}],
                    'HumanoidRotateLeftButton': [{'device': 'Keyboard', 'key': 'Key_LeftArrow', 'modifiers': []}],
                    'HumanoidRotateRightButton': [{'device': 'Keyboard', 'key': 'Key_RightArrow', 'modifiers': []}],
                },
            },
        }
        vk_map = resolve_onfoot_turn_vk_map(arrow_walk_binds)
        self.assertNotIn(VK_UP, vk_map)
        self.assertEqual(vk_map[VK_LEFT], 'yaw_left')
        self.assertEqual(vk_map[VK_RIGHT], 'yaw_right')
        assist.close()

    def test_onfoot_wasd_os_repeat_filter_preserves_nvda_speech_while_walking(self) -> None:
        move_vks = resolve_onfoot_move_vks(None)
        self.assertEqual(move_vks, frozenset({ord('W'), ord('A'), ord('S'), ord('D')}))

        gate = DashboardKeyGate()
        gate.configure(on_foot_scanner_active=True)
        gate.configure_flight_repeat_filter(active=True, axis_vks=move_vks)

        for vk in (ord('W'), ord('A'), ord('S'), ord('D')):
            # Initial KEY_DOWN passes straight through to Elite Dangerous
            self.assertFalse(gate.handle_key(vk, True, live_modifiers=(False, False, False)))
            # Subsequent 30Hz OS repeats while held are swallowed so NVDA speech is never cut
            self.assertTrue(gate.handle_key(vk, True, live_modifiers=(False, False, False)))
            # Sprinting (Shift + W) repeats are also swallowed on foot
            self.assertTrue(gate.handle_key(vk, True, live_modifiers=(False, False, True)))
            # Final KEY_UP passes straight through so movement stops instantaneously
            self.assertFalse(gate.handle_key(vk, False))

        # Menu/dashboard open disables repeat suppression immediately
        gate.configure(on_foot_scanner_active=False)
        gate.configure_flight_repeat_filter(active=False)
        self.assertFalse(gate.handle_key(ord('W'), True, live_modifiers=(False, False, False)))
        self.assertFalse(gate.handle_key(ord('W'), True, live_modifiers=(False, False, False)))


if __name__ == '__main__':
    unittest.main()
