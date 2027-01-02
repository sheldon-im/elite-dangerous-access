"""Offline unit tests for 60 Hz continuous Vernier audio, OLS t_zero release, Choice 1A, and polling isolation."""
from __future__ import annotations

import threading
import time
import unittest
from unittest.mock import patch

from elite_access.onfoot_beacon import DEFAULT_BEACON_MODE, OnFootChimeBeacon
from elite_access.onfoot_vernier_audio import (
    compute_controllable_acquire_deg,
    compute_effective_acquire_deg,
    compute_ols_yaw_rate_dps,
    compute_tzero_react_s,
    compute_vernier_pan,
    compute_vernier_pitch_ratio,
    compute_walk_hold_tick_interval_s,
    evaluate_tzero_release,
    synth_lock_confirm_wav,
    synth_slowdown_cue_wav,
    synth_vernier_loop_wav,
    synth_walk_hold_tick_wav,
    synth_wall_ahead_thud_wav,
)
from elite_access.ui.monitor_polling import MonitorPollingMixin
from elite_access.ui.polling import _PollLoopState
from elite_access.ui.snapshots import SnapshotsMixin
from native.hubs.humanoid_state.views import HumanoidStateSnapshot, OnFootPlayerPose, OnFootTarget


class _FakeVernierBackend:
    def __init__(self) -> None:
        self.updates: list[dict] = []
        self.locks: int = 0
        self.ticks: list[float] = []
        self.walls: int = 0
        self.releases: int = 0
        self.stopped: int = 0
        self.closed: bool = False

    def update_vernier(self, *, pan, pitch_ratio, gain, tremolo_hz=0.0, active=True, now=None) -> None:
        self.updates.append({
            'pan': pan, 'pitch_ratio': pitch_ratio, 'gain': gain,
            'tremolo_hz': tremolo_hz, 'active': active, 'now': now,
        })

    def play_lock_confirm(self) -> None:
        self.locks += 1

    def play_walk_hold_tick(self, gain: float = 0.22) -> None:
        self.ticks.append(gain)

    def play_wall_ahead(self) -> None:
        self.walls += 1

    def play_slowdown(self) -> None:
        self.slowdowns = getattr(self, 'slowdowns', 0) + 1

    def play_release(self) -> None:
        self.releases += 1

    def stop_directional(self) -> None:
        self.stopped += 1

    def close(self) -> None:
        self.closed = True


class OnFootVernierTests(unittest.TestCase):
    def test_default_mode_is_vernier_60hz_and_controllability_bound(self) -> None:
        self.assertEqual(DEFAULT_BEACON_MODE, 'vernier_60hz')
        self.assertAlmostEqual(compute_controllable_acquire_deg(35.0), 2.80, places=2)
        self.assertAlmostEqual(compute_controllable_acquire_deg(46.8), 2.80, places=2)
        self.assertAlmostEqual(compute_controllable_acquire_deg(63.3), 3.03, places=2)
        self.assertAlmostEqual(compute_controllable_acquire_deg(120.0), 5.00, places=2)

    def test_zero_front_sign_inversion_and_monotonic_pitch(self) -> None:
        for az in range(-149, 150):
            pan = compute_vernier_pan(float(az), rear_turn_sign=-1 if az > 0 else 1)
            if az > 0:
                self.assertGreaterEqual(pan, 0.0)
            elif az < 0:
                self.assertLessEqual(pan, 0.0)
            else:
                self.assertEqual(pan, 0.0)
        # Progressive pan curve (theta_p=28 deg): 25 deg is clearly right without early saturation
        pan_25 = compute_vernier_pan(25.0)
        self.assertGreater(pan_25, 0.65)
        self.assertLess(pan_25, 0.80)
        # Rear hemisphere >= 150 deg honors rear_turn_sign latch
        self.assertGreater(compute_vernier_pan(-170.0, rear_turn_sign=1), 0.9)
        self.assertLess(compute_vernier_pan(170.0, rear_turn_sign=-1), -0.9)

        prev_r = compute_vernier_pitch_ratio(0.0)
        self.assertAlmostEqual(prev_r, 1.0, places=5)
        for deg in range(5, 181, 5):
            cur_r = compute_vernier_pitch_ratio(float(deg))
            self.assertLess(cur_r, prev_r)
            prev_r = cur_r

    def test_ols_yaw_rate_and_tzero_release(self) -> None:
        # Smooth right sweep at 40 deg/s across 350 -> 362 wrap boundary
        hist = [(1.00, 358.0), (1.02, 358.8), (1.04, 359.6), (1.06, 0.4)]
        dps = compute_ols_yaw_rate_dps(hist)
        self.assertIsNotNone(dps)
        assert dps is not None
        self.assertAlmostEqual(dps, 40.0, delta=0.5)
        self.assertTrue(evaluate_tzero_release(8.0, dps, armed=True, t_react_s=0.23))
        self.assertFalse(evaluate_tzero_release(20.0, dps, armed=True, t_react_s=0.23))
        self.assertFalse(evaluate_tzero_release(-8.0, dps, armed=True, t_react_s=0.23))

        # Noisy sign-reversing sequence rejected
        noisy = [(1.00, 10.0), (1.02, 11.2), (1.04, 10.5), (1.06, 11.4)]
        self.assertIsNone(compute_ols_yaw_rate_dps(noisy))
        # Stationary camera rejected
        still = [(1.00, 10.0), (1.02, 10.0), (1.04, 10.0)]
        self.assertIsNone(compute_ols_yaw_rate_dps(still))
        # Slightly slower 0.07s heavy-tick cadence still yields valid OLS rate within 0.26s window
        heavy = [(1.00, 10.0), (1.07, 14.2), (1.14, 18.4), (1.21, 22.6)]
        dps_heavy = compute_ols_yaw_rate_dps(heavy)
        self.assertIsNotNone(dps_heavy)
        assert dps_heavy is not None
        self.assertAlmostEqual(dps_heavy, 60.0, delta=0.5)

    def test_wav_synthesizers_produce_valid_riff(self) -> None:
        for wav in (
            synth_vernier_loop_wav(),
            synth_lock_confirm_wav(),
            synth_walk_hold_tick_wav(),
            synth_wall_ahead_thud_wav(),
        ):
            self.assertTrue(wav.startswith(b'RIFF'))
            self.assertGreater(len(wav), 1000)
        self.assertAlmostEqual(compute_walk_hold_tick_interval_s(3.0), 1.00, places=3)
        self.assertAlmostEqual(compute_walk_hold_tick_interval_s(30.0), 1.20, places=3)

    def test_vernier_scheduler_choice_1a_walk_hold_and_non_directional_wall_alert(self) -> None:
        now = [100.0]
        vb = _FakeVernierBackend()
        beacon = OnFootChimeBeacon(backend_factory=lambda: vb, clock=lambda: now[0], start_thread=False)
        beacon.set_enabled(True)

        def _t(az: float, dist: float = 15.0) -> OnFootTarget:
            return OnFootTarget(
                target_id='t:1', category='terminal', kind='concourse_terminal', name='T',
                local_xyz=(0.0, 0.0, dist), distance_m=dist, azimuth_deg=az,
            )

        # Off-center right with forward_blocked: pan stays RIGHT (never inverted!), wall thud fires non-directionally
        beacon.update_target(_t(25.0), forward_blocked=True, preferred_turn_sign=-1, acquire_deg=2.8)
        self.assertTrue(beacon.step())
        self.assertGreater(vb.updates[-1]['pan'], 0.65)
        self.assertTrue(vb.updates[-1]['active'])
        self.assertEqual(vb.walls, 1)

        # Rear > 90 deg engages 4.5 Hz tremolo
        now[0] += 0.1
        beacon.update_target(_t(-120.0), forward_blocked=False, acquire_deg=2.8)
        self.assertTrue(beacon.step())
        self.assertLess(vb.updates[-1]['pan'], -0.95)
        self.assertEqual(vb.updates[-1]['tremolo_hz'], 4.5)

        # Acquiring center plays ascending 2-tone lock confirm and fades out continuous tone
        now[0] += 0.1
        beacon.update_target(
            _t(1.2, dist=16.5), forward_blocked=False, acquire_deg=2.8,
            wedge_min_az_deg=-7.8, wedge_max_az_deg=10.2, wedge_half_width_deg=9.0,
        )
        self.assertTrue(beacon.step())
        self.assertEqual(vb.locks, 1)
        self.assertFalse(vb.updates[-1]['active'])
        self.assertEqual(len(vb.ticks), 0)

        # Walking gently inside buffered wedge emits quiet 1A assurance tick every ~1.10 s
        now[0] += 0.50
        beacon.update_target(
            _t(4.0, dist=16.5), forward_blocked=False, acquire_deg=2.8,
            wedge_min_az_deg=-5.0, wedge_max_az_deg=13.0, wedge_half_width_deg=9.0,
        )
        beacon.step()
        self.assertEqual(len(vb.ticks), 0)
        now[0] += 0.65
        beacon.step()
        self.assertEqual(len(vb.ticks), 1)
        self.assertLess(vb.ticks[0], 0.30)

        # Leaving wedge resumes continuous Vernier tone
        now[0] += 0.05
        beacon.update_target(
            _t(12.0, dist=16.5), forward_blocked=False, acquire_deg=2.8,
            wedge_min_az_deg=3.0, wedge_max_az_deg=21.0, wedge_half_width_deg=9.0,
        )
        beacon.step()
        self.assertTrue(vb.updates[-1]['active'])
        self.assertGreater(vb.updates[-1]['pan'], 0.35)
        beacon.close()
        self.assertTrue(vb.closed)

    def test_ui_provider_turning_fast_defers_heavy_reads_up_to_450ms_cap(self) -> None:
        calls: list[tuple[bool, bool]] = []

        class _FakeReader:
            def read_humanoid_state(self, _ctx, *, read_markers=False, fast_pose_only=False, **_kw):
                calls.append((bool(fast_pose_only), bool(read_markers)))
                snap = HumanoidStateSnapshot(
                    on_foot=True, zone='concourse',
                    pose=OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0)),
                )
                return snap, time.monotonic_ns()

        class _FakeProv(SnapshotsMixin, MonitorPollingMixin):
            IDLE_POLL_SECONDS = 0.22
            COMPASS_POLL_SECONDS = 0.05

            def __init__(self) -> None:
                self._lock = threading.RLock()
                self._wake = threading.Event()
                self._context = object()
                self._input_gate = None
                self._last_native_status = None
                self._last_ui_root_snapshot = None
                self._last_humanoid_snapshot = HumanoidStateSnapshot(on_foot=True, zone='concourse')
                self._last_humanoid_ns = None
                self._last_humanoid_navmesh = None
                self._last_humanoid_physics_grid = None
                self._onfoot_read_seq = 0
                self._onfoot_discovery_interval_s = 0.20
                self._onfoot_markers_interval_s = 0.06
                self._onfoot_discovery_mono = 100.0
                self._onfoot_markers_mono = 100.0
                self._onfoot_tracked_entity_addr = 0
                self._onfoot_turning_fast = False
                self._onfoot_turning_fast_since = 0.0
                self._cockpit_ui_absent_confirmed = True

            def has_active_ui_context(self) -> bool:
                return False

        prov = _FakeProv()
        ls = _PollLoopState()
        cfg = {
            'input_epoch': 0, 'gui_focus': None, 'compass_streaming': False, 'compass_cb': None,
            'hud_monitor': False, 'hud_monitor_cb': None, 'hud_monitor_iv': 1.0, 'hud_monitor_topic': 'all',
            'sc_monitor': False, 'sc_monitor_cb': None, 'sc_monitor_iv': 1.0, 'sc_last_idx': 0,
            'orbital_monitor': False, 'orbital_monitor_cb': None, 'orbital_monitor_iv': 1.0,
            'docking_monitor': False, 'docking_monitor_cb': None, 'docking_monitor_iv': 1.0,
            'cs_monitor': False, 'cs_monitor_cb': None, 'cs_monitor_iv': 1.0, 'cs_monitor_read_combat': False,
            'collision_monitor': False, 'collision_monitor_cb': None, 'collision_monitor_iv': 1.0,
            'radar_monitor': False, 'radar_monitor_cb': None, 'radar_monitor_iv': 1.0,
            'onfoot_monitor': True, 'onfoot_monitor_cb': None, 'onfoot_monitor_iv': 0.02,
        }
        fake_reader = _FakeReader()
        with patch('elite_access.ui.snapshots.time.monotonic', return_value=100.10):
            prov.set_onfoot_turning_fast(True)
        with patch('elite_access.ui.monitor_polling.time.monotonic', return_value=100.35):
            # 0.25s since turning_fast (< 0.45s), even though 0.35s since last discovery (> 0.20s): MUST stay fast_pose_only!
            prov._poll_cockpit_monitors(fake_reader, ls, cfg, True)
        self.assertEqual(calls[-1], (True, False))

        with patch('elite_access.ui.monitor_polling.time.monotonic', return_value=100.60):
            # 0.50s since turning_fast (>= 0.45s cap): MUST allow discovery & markers!
            prov._poll_cockpit_monitors(fake_reader, ls, cfg, True)
        self.assertEqual(calls[-1], (False, True))

    def test_adaptive_tzero_lead_and_slowdown_cue_dispatch(self) -> None:
        self.assertAlmostEqual(compute_tzero_react_s(40.0), 0.24, places=4)
        self.assertAlmostEqual(compute_tzero_react_s(67.5), 0.30, places=4)
        self.assertAlmostEqual(compute_tzero_react_s(95.0), 0.36, places=4)
        # Default adaptive lead compensates for ED's 95 deg/s keyboard acceleration ramp
        self.assertTrue(evaluate_tzero_release(33.0, 95.0, armed=True))
        self.assertFalse(evaluate_tzero_release(37.0, 95.0, armed=True))
        # Effective acquire widens gently in open corridors and stays crisp on tight/close targets
        self.assertAlmostEqual(compute_effective_acquire_deg(45.0, wedge_half_width_deg=18.0, distance_m=15.0), 6.0, places=2)
        self.assertAlmostEqual(compute_effective_acquire_deg(45.0, wedge_half_width_deg=12.0, distance_m=12.0), 4.56, places=2)
        self.assertAlmostEqual(compute_effective_acquire_deg(45.0, wedge_half_width_deg=18.0, distance_m=3.5), 2.80, places=2)
        self.assertAlmostEqual(compute_effective_acquire_deg(45.0, wedge_half_width_deg=18.0, distance_m=15.0, tight_target=True), 2.80, places=2)
        # Valid RIFF WAV and beacon dispatch
        self.assertTrue(synth_slowdown_cue_wav().startswith(b'RIFF'))
        vb = _FakeVernierBackend()
        beacon = OnFootChimeBeacon(backend_factory=lambda: vb, start_thread=False)
        beacon.play_slowdown_cue()
        self.assertEqual(getattr(vb, 'slowdowns', 0), 1)
        beacon.close()


if __name__ == '__main__':
    unittest.main()
