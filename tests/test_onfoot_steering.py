"""Offline unit tests for Tier 1/Tier 2 world-anchored on-foot steering and speech coexistence."""
from __future__ import annotations

from dataclasses import dataclass
import math
import unittest

from elite_access.onfoot_beacon import OnFootChimeBeacon
from elite_access.onfoot_steering import (
    ONFOOT_STALL_LIMIT,
    TIER2_OMEGA_DEFAULT_DPS,
    TIER2_OMEGA_MAX_DPS,
    TIER2_OMEGA_MIN_DPS,
    OnFootSteeringAssist,
    build_world_arc_anchor,
    check_corner_fillet_feasible,
    check_open_field_arc_feasible,
    clamp_omega_assist_dps,
    compute_corner_fillet_geometry,
    compute_tier2_feedforward_omega_dps,
    compute_world_arc_radius_m,
    filter_deferred_fillet_speech,
    resolve_onfoot_repeat_vks,
)
from elite_access.runtime.monitors_onfoot import OnFootMonitorsMixin
from native.hubs.humanoid_state.views import HumanoidStateSnapshot, OnFootPlayerPose, OnFootTarget


def _target(az_deg: float, tid: str = 'vendor:1', dist_m: float = 15.0) -> OnFootTarget:
    return OnFootTarget(
        target_id=tid, category='vendor', kind='inter_astra', name='Ambrose',
        local_xyz=(0.0, 0.0, dist_m), distance_m=dist_m, azimuth_deg=az_deg,
    )


class OnFootSteeringTests(unittest.TestCase):
    def test_tier1_default_emits_zero_synthetic_auto_turns_and_zero_entry_arcs(self) -> None:
        now_ns = [10_000_000_000]
        sent: list[tuple[str, tuple[str, ...], float]] = []
        assist = OnFootSteeringAssist(
            key_sender=lambda k, m, d: (sent.append((k, m, d)), True)[1],
            human_input_probe=lambda: (False, 0),
            clock_ns=lambda: now_ns[0],
            start_thread=False,
        )
        assist.set_enabled(True)
        assist.update_context(
            foreground=True, menu_open=False, dashboard_open=False, interact_ready=False,
            forward_walk_held=True, speed_m_s=3.5, lateral_clear_m=6.0,
        )
        for az in (12.0, 35.0, 52.0, 90.0):
            now_ns[0] += 200_000_000
            assist.update_target(_target(az))
            self.assertIsNone(assist.step_once())
        self.assertEqual(sent, [])
        self.assertFalse(assist.status()['damper_enabled'])
        self.assertFalse(assist.status()['tier2_auto_steer'])
        assist.close()

    def test_tier2_world_arc_and_corner_fillet_geometry_bounds(self) -> None:
        self.assertEqual(clamp_omega_assist_dps(20.0), TIER2_OMEGA_MIN_DPS)
        self.assertEqual(clamp_omega_assist_dps(80.0), TIER2_OMEGA_MAX_DPS)
        self.assertAlmostEqual(compute_world_arc_radius_m(1.5, 40.0), 3.0, places=3)
        self.assertAlmostEqual(compute_world_arc_radius_m(4.0, 40.0), 4.0 / math.radians(40.0), places=3)

        # Open-field 45..60 deg entry arc requires speed >= 0.4 and wall clearance >= R*(1-cos a)+0.85
        ok, r_arc = check_open_field_arc_feasible(52.0, 3.0, lateral_clear_m=4.0, sample_clearances_m=(1.2, 1.5))
        self.assertTrue(ok)
        self.assertGreaterEqual(r_arc, 3.0)
        self.assertFalse(check_open_field_arc_feasible(52.0, 0.2, lateral_clear_m=4.0)[0])
        self.assertFalse(check_open_field_arc_feasible(65.0, 3.0, lateral_clear_m=4.0)[0])
        self.assertFalse(check_open_field_arc_feasible(52.0, 3.0, lateral_clear_m=1.0)[0])
        self.assertFalse(check_open_field_arc_feasible(52.0, 3.0, lateral_clear_m=4.0, sample_clearances_m=(0.70,))[0])

        # Corner fillet geometry: 4.0m wide 90-deg corridor at R=3.5 -> inner clearance < 0.85, wide 5.0m -> ok!
        c_narrow, t_narrow = compute_corner_fillet_geometry(4.0, 3.5, 90.0)
        self.assertAlmostEqual(t_narrow, 3.5, places=3)
        self.assertLess(c_narrow, 2.0)
        ok_wide, _rw, c_wide, t_wide = check_corner_fillet_feasible(5.5, 90.0, 5.0, 2.0, omega_assist_max_dps=40.0)
        self.assertTrue(ok_wide)
        self.assertGreaterEqual(c_wide, 0.85)
        self.assertGreater(t_wide, 2.5)
        self.assertFalse(check_corner_fillet_feasible(5.5, 90.0, 25.0, 2.0)[0])  # entry misaligned (>15 deg)

        # World-anchored arc avoids vanishing-carrot paradox: tangent comes from fixed world center
        anchor = build_world_arc_anchor((0.0, 0.0), (0.0, 1.0), 1, 4.0, 50.0)
        self.assertAlmostEqual(anchor.center_xz[0], 4.0, places=4)
        self.assertAlmostEqual(anchor.center_xz[1], 0.0, places=4)
        tx, tz = anchor.tangent_heading_at_xz((0.0, 0.0))
        self.assertAlmostEqual(tx, 0.0, places=4)
        self.assertAlmostEqual(tz, 1.0, places=4)
        omega = compute_tier2_feedforward_omega_dps(3.0, anchor.curvature_inv_m(), 10.0, omega_assist_max_dps=40.0)
        self.assertLessEqual(abs(omega), TIER2_OMEGA_MAX_DPS)

    def test_tier2_optin_feedforward_manual_yield_camera_yaw_stall_and_speech_deferral(self) -> None:
        now_ns = [20_000_000_000]
        sent: list[tuple[str, tuple[str, ...], float]] = []
        human_state = [False, 0]

        assist = OnFootSteeringAssist(
            key_sender=lambda k, m, d: (sent.append((k, m, d)), True)[1],
            human_input_probe=lambda: (human_state[0], human_state[1]),
            clock_ns=lambda: now_ns[0],
            start_thread=False,
            tier2_auto_steer=True,
            omega_assist_max_dps=TIER2_OMEGA_DEFAULT_DPS,
        )
        assist.set_enabled(True)
        pose0 = OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0))
        assist.update_context(
            foreground=True, menu_open=False, dashboard_open=False, interact_ready=False,
            forward_walk_held=True, speed_m_s=3.0, lateral_clear_m=5.0, pose=pose0,
        )
        assist.update_target(_target(52.0))

        # 1. Active Tier 2 open-field arc while holding W fires yaw_right & enters active fillet!
        res = assist.step_once()
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res[0], 'yaw_right')
        self.assertTrue(assist.is_active_fillet())

        # 2. Speech deferral: non-urgent speech deferred during active fillet, urgent >=80 spoken immediately!
        @dataclass(frozen=True)
        class _Lease:
            scope: str = 'status'

        @dataclass(frozen=True)
        class _Msg:
            text: str
            priority: int
            key: str
            lease: _Lease | None = None

        class _DummyRt:
            def message_is_current(self, _m) -> bool:
                return True

        rt = _DummyRt()
        low_msg = _Msg('Info', 60, 'onfoot:info')
        high_msg = _Msg('Warning!', 90, 'onfoot:warn')
        kept = filter_deferred_fillet_speech(rt, [low_msg, high_msg], assist)
        self.assertEqual(kept, [high_msg])

        # Releasing W (forward_walk_held=False) yields immediately & flushes deferred speech!
        assist.update_context(forward_walk_held=False)
        self.assertFalse(assist.is_active_fillet())
        flushed = filter_deferred_fillet_speech(rt, [], assist)
        self.assertEqual(flushed, [low_msg])

        # 3. 0ms immediate manual yield on any manual look/arrow key!
        assist.update_context(forward_walk_held=True, speed_m_s=3.0, lateral_clear_m=5.0, pose=pose0)
        human_state[0] = True
        now_ns[0] += 150_000_000
        self.assertIsNone(assist.step_once())
        self.assertFalse(assist.is_active_fillet())
        human_state[0] = False
        human_state[1] = now_ns[0]

        # 4. Camera-yaw stall guard: rotating camera yaw prevents false stall even when target az stays constant!
        now_ns[0] += 250_000_000
        yaw = 10.0
        assist.update_heading(yaw)
        for _ in range(ONFOOT_STALL_LIMIT + 1):
            assist.update_target(_target(20.0))
            step = assist.step_once()
            self.assertIsNotNone(step)
            yaw += 3.5  # Camera IS responding!
            assist.update_heading(yaw)
            now_ns[0] += 150_000_000
        self.assertFalse(assist.status()['backing_off'])

        # If camera yaw freezes (< 0.8 deg/pulse) for ONFOOT_STALL_LIMIT pulses -> stall backoff engages!
        for _ in range(ONFOOT_STALL_LIMIT):
            assist.update_target(_target(20.0))
            assist.step_once()
            assist.update_heading(yaw + 0.1)
            now_ns[0] += 150_000_000
        assist.update_target(_target(20.0))
        self.assertIsNone(assist.step_once())
        self.assertTrue(assist.status()['backing_off'])
        assist.close()

    def test_resolve_onfoot_repeat_vks_includes_wasd_and_look_arrows(self) -> None:
        vks = resolve_onfoot_repeat_vks(None)
        for expected in (ord('W'), ord('A'), ord('S'), ord('D'), 0x25, 0x26, 0x27, 0x28):
            self.assertIn(expected, vks)

    def test_monitors_onfoot_propnpc_never_exempted_and_open_side_expanded_to_35_deg(self) -> None:
        class _DummyRt(OnFootMonitorsMixin):
            def _latest_humanoid_physics_grid(self):
                return None

        rt = _DummyRt()
        pose = OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0))
        # PropNPC at z=0.9m (< 1.25m) while approaching final target at z=1.8m (az=25 deg) + left open / right wall
        # Dynamic PropNPC MUST NOT be exempted in final LOS approach, and open side triggers at |az|=25 (<35)!
        snap = HumanoidStateSnapshot(
            on_foot=True, zone='concourse', pose=pose,
            dynamic_obstacles=(
                (0.0, 0.0, 0.9, 0.45),   # directly ahead (< 1.25m, >= 1.25m from goal_w)
                (1.1, 0.0, 0.0, 0.45),   # blocks right side (~0.35m right clearance vs 3.5m left clearance)
            ),
        )
        tgt = OnFootTarget(
            target_id='v:1', category='vendor', kind='inter_astra', name='Ambrose',
            world_pos=(0.65, 0.0, 2.05), local_xyz=(0.65, 0.0, 2.05),
            distance_m=2.15, azimuth_deg=17.6, has_exact_3d=True,
        )
        blk, sign = rt._lead_guide_clearance_hints(snap, None, None, tgt, inter_cnt=0)
        self.assertTrue(blk)
        self.assertEqual(sign, -1)

        # Also verify open-side preference expands to |az| < 35 deg (e.g. az=30 deg) when forward blocked
        tgt_30 = OnFootTarget(
            target_id='v:1', category='vendor', kind='inter_astra', name='Ambrose',
            world_pos=(1.5, 0.0, 2.6), local_xyz=(1.5, 0.0, 2.6),
            distance_m=3.0, azimuth_deg=30.0, has_exact_3d=True,
        )
        blk30, sign30 = rt._lead_guide_clearance_hints(snap, None, None, tgt_30, inter_cnt=0)
        self.assertTrue(blk30)
        self.assertEqual(sign30, -1)

        # Tier 1 default beacon from _ensure_onfoot_beacon sets tier1_steering=True
        b = rt._ensure_onfoot_beacon()
        self.assertIsInstance(b, OnFootChimeBeacon)
        self.assertTrue(b._tier1_steering)
        b.close()


if __name__ == '__main__':
    unittest.main()
