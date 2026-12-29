"""Unit tests for the 3D HRTF spatial compass beacon and Left Alt + C hotkey."""
from __future__ import annotations

import io
import unittest
import wave

from native.hubs.scaleform.models import CompassSnapshot
from elite_access.dashboard_input import DashboardKeyGate, FLIGHT_HOTKEY_MAP
from elite_access.spatial_beacon import (
    SpatialCompassBeacon,
    synth_ascending_two_tone,
    synth_thick_solid_tone,
)


class _FakeHrtfBackend:
    def __init__(self, *, solid_wav: bytes, chime_wav: bytes) -> None:
        self.solid_wav = solid_wav
        self.chime_wav = chime_wav
        self.calls: list[tuple[tuple[float, float, float], float, float]] = []
        self.chimes = 0
        self.closed = False

    def set_solid(self, position: tuple[float, float, float], gain: float, pitch_bend: float) -> None:
        self.calls.append((position, gain, pitch_bend))

    def play_lock_chime(self) -> None:
        self.chimes += 1

    def close(self) -> None:
        self.closed = True


class SpatialBeaconTests(unittest.TestCase):
    def test_waveform_generators_produce_valid_mono_16bit_wav(self):
        for data in (synth_thick_solid_tone(), synth_ascending_two_tone()):
            with wave.open(io.BytesIO(data), 'rb') as wf:
                self.assertEqual(wf.getnchannels(), 1)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertEqual(wf.getframerate(), 44100)
                self.assertGreater(wf.getnframes(), 10000)

    def test_alignment_chime_is_smooth_low_fatigue_and_balanced_gain(self):
        import struct
        from elite_access.spatial_beacon import CHIME_GAIN

        chime_wav = synth_ascending_two_tone()
        with wave.open(io.BytesIO(chime_wav), 'rb') as wf:
            self.assertEqual(wf.getnchannels(), 1)
            self.assertEqual(wf.getsampwidth(), 2)
            self.assertEqual(wf.getframerate(), 44100)
            raw = wf.readframes(wf.getnframes())
        samples = [s / 32767.0 for s in struct.unpack(f'<{len(raw) // 2}h', raw)]
        peak = max(abs(s) for s in samples)
        # Balanced peak headroom & non-fatiguing gain
        self.assertGreater(peak, 0.45)
        self.assertLessEqual(peak, 0.66)
        self.assertLessEqual(CHIME_GAIN, 0.72)
        # Raised-cosine soft attack has near-zero initial transient (no click)
        self.assertLess(max(abs(s) for s in samples[:80]), 0.08)
        # Smooth release fades gently to silence at end
        self.assertLess(max(abs(s) for s in samples[-200:]), 0.05)

    def test_solid_tone_tracks_3d_vector_and_fires_single_chime_with_hysteresis(self):
        created: list[_FakeHrtfBackend] = []

        def factory(*, solid_wav, chime_wav):
            b = _FakeHrtfBackend(solid_wav=solid_wav, chime_wav=chime_wav)
            created.append(b)
            return b

        beacon = SpatialCompassBeacon(backend_factory=factory)
        try:
            self.assertTrue(beacon.set_enabled(True))
            self.assertEqual(len(created), 1)
            backend = created[0]

            # Off-axis target right & up -> solid tone audible in 3D space, no chime
            off = CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(0.6, 0.6, 0.529), azimuth_deg=45.0, elevation_deg=32.0,
                off_axis_deg=53.0, aligned=False, validated=True,
            )
            beacon.update_compass(off)
            for _ in range(10):
                beacon.step_once()
            pos, gain, pitch = backend.calls[-1]
            self.assertGreater(gain, 0.4)
            self.assertGreater(pos[0], 0.5)   # +X right
            self.assertGreater(pos[2], 0.5)   # +Z up
            self.assertGreater(pitch, 1.02)
            self.assertEqual(backend.chimes, 0)

            # Enter alignment cone (<= 5.5 deg) -> solid tone fades out, chime fires ONCE
            locked = CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(0.02, 0.999, 0.01), azimuth_deg=1.1, elevation_deg=0.6,
                off_axis_deg=2.0, aligned=True, validated=True,
            )
            beacon.update_compass(locked)
            for _ in range(15):
                beacon.step_once()
            self.assertEqual(backend.chimes, 1)
            self.assertEqual(backend.calls[-1][1], 0.0)

            # Slight drift within hysteresis band (8.0 deg <= 9.5 deg) -> stays locked, no re-chime
            band = CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(0.14, 0.990, 0.0), azimuth_deg=8.0, elevation_deg=0.0,
                off_axis_deg=8.0, aligned=False, validated=True,
            )
            beacon.update_compass(band)
            for _ in range(5):
                beacon.step_once()
            self.assertEqual(backend.chimes, 1)
            self.assertEqual(backend.calls[-1][1], 0.0)

            # Exit hysteresis (> 9.5 deg) -> solid tone smoothly resumes
            exited = CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(-0.3, 0.954, 0.0), azimuth_deg=-17.5, elevation_deg=0.0,
                off_axis_deg=17.5, aligned=False, validated=True,
            )
            beacon.update_compass(exited)
            for _ in range(10):
                beacon.step_once()
            self.assertGreater(backend.calls[-1][1], 0.4)

            # Re-enter alignment -> fires second chime
            beacon.update_compass(locked)
            beacon.step_once()
            self.assertEqual(backend.chimes, 2)
        finally:
            beacon.close()
        self.assertTrue(created[0].closed)

    def test_silences_immediately_on_dock_panel_dashboard_or_no_target(self):
        created: list[_FakeHrtfBackend] = []
        beacon = SpatialCompassBeacon(
            backend_factory=lambda *, solid_wav, chime_wav: (
                created.append(_FakeHrtfBackend(solid_wav=solid_wav, chime_wav=chime_wav)) or created[-1]
            )
        )
        try:
            beacon.set_enabled(True)
            snap = CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(0.7, 0.714, 0.0), azimuth_deg=44.4, elevation_deg=0.0,
                off_axis_deg=44.4, aligned=False, validated=True,
            )
            beacon.update_compass(snap)
            for _ in range(10):
                beacon.step_once()
            self.assertGreater(created[0].calls[-1][1], 0.4)

            # Open External Panel (GuiFocus=2) -> must silence
            beacon.update_context(gui_focus=2)
            for _ in range(15):
                beacon.step_once()
            self.assertEqual(created[0].calls[-1][1], 0.0)

            # Back to flight, then docked -> must silence
            beacon.update_context(gui_focus=0, docked=True)
            for _ in range(10):
                beacon.step_once()
            self.assertEqual(created[0].calls[-1][1], 0.0)
        finally:
            beacon.close()

    def test_behind_target_uses_silence_gapped_steady_pulse(self):
        import time as _t

        created: list[_FakeHrtfBackend] = []
        beacon = SpatialCompassBeacon(
            backend_factory=lambda *, solid_wav, chime_wav: (
                created.append(_FakeHrtfBackend(solid_wav=solid_wav, chime_wav=chime_wav)) or created[-1]
            )
        )
        try:
            beacon.set_enabled(True)
            behind = CompassSnapshot(
                active=True, in_front=False, prev_dir=3,
                vector=(0.0, -1.0, 0.0), azimuth_deg=180.0, elevation_deg=0.0,
                off_axis_deg=180.0, aligned=False, validated=True,
            )
            beacon.update_compass(behind)
            # Force ON phase
            beacon._phase_t0 = _t.monotonic() - 0.05
            for _ in range(8):
                beacon.step_once()
            self.assertGreater(created[0].calls[-1][1], 0.4)
            # Force OFF (silence) phase
            beacon._phase_t0 = _t.monotonic() - 0.25
            for _ in range(10):
                beacon.step_once()
            self.assertEqual(created[0].calls[-1][1], 0.0)
        finally:
            beacon.close()

    def test_left_alt_c_triggers_compass_beacon_and_right_alt_c_is_ignored(self):
        self.assertEqual(FLIGHT_HOTKEY_MAP.get('c'), 'compass_beacon')
        self.assertEqual(FLIGHT_HOTKEY_MAP.get('g'), 'compass_angle')
        gate = DashboardKeyGate()
        # Left Alt + C -> consumed & enqueued, then KEY_UP cleanly swallowed on release
        consumed = gate.handle_key(ord('C'), True, live_modifiers=(True, False, False), alt_sides=(True, False))
        self.assertTrue(consumed)
        self.assertEqual(gate.commands.get_nowait(), 'hud:compass_beacon')
        self.assertTrue(
            gate.handle_key(ord('C'), False, live_modifiers=(True, False, False), alt_sides=(True, False))
        )
        # Left Alt + G -> instant compass angle readout, then KEY_UP cleanly swallowed on release
        consumed_g = gate.handle_key(ord('G'), True, live_modifiers=(True, False, False), alt_sides=(True, False))
        self.assertTrue(consumed_g)
        self.assertEqual(gate.commands.get_nowait(), 'hud:compass_angle')
        self.assertTrue(
            gate.handle_key(ord('G'), False, live_modifiers=(True, False, False), alt_sides=(True, False))
        )
        # Right Alt + C / G -> ignored (protects Korean Hangul toggle)
        consumed_r = gate.handle_key(ord('C'), True, live_modifiers=(True, False, False), alt_sides=(False, True))
        self.assertFalse(consumed_r)
        consumed_rg = gate.handle_key(ord('G'), True, live_modifiers=(True, False, False), alt_sides=(False, True))
        self.assertFalse(consumed_rg)

    def test_compass_align_assist_nudges_smoothly_in_cone_and_yields_to_human(self):
        from elite_access.compass_align_assist import CompassAlignAssist, compute_align_pulse

        # Pure horizontal error outside yaw cone (> 30 deg) or behind -> no auto pulse
        far = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.6, 0.8, 0.0), azimuth_deg=36.9, elevation_deg=0.0,
            off_axis_deg=36.9, aligned=False, validated=True,
        )
        self.assertIsNone(compute_align_pulse(far))
        behind = CompassSnapshot(
            active=True, in_front=False, prev_dir=3,
            vector=(0.0, -1.0, 0.0), azimuth_deg=180.0, elevation_deg=0.0,
            off_axis_deg=180.0, aligned=False, validated=True,
        )
        self.assertIsNone(compute_align_pulse(behind))

        # High front-hemisphere vertical pitch (e.g. +85 deg overhead) -> auto-levels pitch!
        overhead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 0.087, 0.996), azimuth_deg=0.0, elevation_deg=85.0,
            off_axis_deg=85.0, aligned=False, validated=True,
        )
        ov_pulse = compute_align_pulse(overhead)
        self.assertIsNotNone(ov_pulse)
        self.assertEqual(ov_pulse[0], 'pitch_up')

        # Inside 4.5 deg settle deadzone -> stops cleanly so Supercruise Assist is never bumped
        settled = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.04, 0.998, 0.04), azimuth_deg=2.3, elevation_deg=2.3,
            off_axis_deg=3.5, aligned=True, validated=True,
        )
        self.assertIsNone(compute_align_pulse(settled))

        # Inside capture cone (<= 25 deg): gentle proportional pulse
        sent = []
        human_state = [False, 0]
        now_ns = [10_000_000_000]
        assist = CompassAlignAssist(
            key_sender=lambda k, m, d: (sent.append((k, m, d)) or True),
            human_input_probe=lambda: tuple(human_state),
            clock_ns=lambda: now_ns[0],
        )
        try:
            assist._enabled = True
            near_up = CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(0.05, 0.96, 0.27), azimuth_deg=3.0, elevation_deg=15.7,
                off_axis_deg=16.0, aligned=False, validated=True,
            )
            assist.update_compass(near_up)

            # While human holds a key -> yields immediately
            human_state[0] = True
            self.assertIsNone(assist.step_once())
            self.assertEqual(sent, [])

            # Human releases key and idles > 0.22s -> sends gentle Key_I pitch_up pulse
            human_state[0] = False
            human_state[1] = now_ns[0] - 500_000_000
            res = assist.step_once()
            self.assertIsNotNone(res)
            self.assertEqual(res[0], 'pitch_up')
            self.assertEqual(sent[-1][0], 'Key_I')
            self.assertLessEqual(sent[-1][2], 0.42)

            # Once settled inside 2.5 deg deadzone -> stops silently
            centered = CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(0.01, 0.999, 0.01), azimuth_deg=0.6, elevation_deg=0.6,
                off_axis_deg=1.0, aligned=True, validated=True,
            )
            assist._last_pulse_s = None
            assist.update_compass(centered)
            self.assertIsNone(assist.step_once())
        finally:
            assist.close()

    def test_escape_vector_full_360_align_steers_behind_and_wide_yaw_without_beacon_enabled(self):
        from elite_access.compass_align_assist import CompassAlignAssist, compute_align_pulse

        # Escape Vector directly behind ship (facing star) -> brisk pitch flip
        behind = CompassSnapshot(
            active=True, in_front=False, prev_dir=3,
            vector=(0.0, -1.0, 0.05), azimuth_deg=180.0, elevation_deg=3.0,
            off_axis_deg=177.0, aligned=False, validated=True,
        )
        self.assertIsNone(compute_align_pulse(behind, full_360=False))
        flip = compute_align_pulse(behind, full_360=True)
        self.assertIsNotNone(flip)
        self.assertEqual(flip[0], 'pitch_up')
        self.assertGreaterEqual(flip[1], 0.5)

        # Wide front-right yaw (65 deg) -> ignored in normal mode, steered in Escape Vector mode
        wide_right = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.906, 0.422, 0.0), azimuth_deg=65.0, elevation_deg=0.0,
            off_axis_deg=65.0, aligned=False, validated=True,
        )
        self.assertIsNone(compute_align_pulse(wide_right, full_360=False))
        yaw_hit = compute_align_pulse(wide_right, full_360=True)
        self.assertIsNotNone(yaw_hit)
        self.assertEqual(yaw_hit[0], 'yaw_right')

        # CompassAlignAssist runs in escape_vector_mode even when user's Left Alt+C beacon is OFF,
        # yields immediately to human input, and stops cleanly when escape_vector_mode turns off.
        sent = []
        human_state = [False, 0]
        now_ns = [20_000_000_000]
        assist = CompassAlignAssist(
            key_sender=lambda k, m, d: (sent.append((k, m, d)) or True),
            human_input_probe=lambda: tuple(human_state),
            clock_ns=lambda: now_ns[0],
        )
        try:
            self.assertFalse(assist.status()['enabled'])
            assist._escape_vector_mode = True
            assist.update_compass(behind)

            # Human holding key -> yields even in escape vector mode
            human_state[0] = True
            self.assertIsNone(assist.step_once())
            self.assertEqual(sent, [])

            # Human idle -> flips toward escape vector
            human_state[0] = False
            res1 = assist.step_once()
            self.assertIsNotNone(res1)
            self.assertEqual(res1[0], 'pitch_up')
            self.assertEqual(sent[-1][0], 'Key_I')

            # Wide yaw once in front
            assist._last_pulse_s = None
            assist.update_compass(wide_right)
            res2 = assist.step_once()
            self.assertIsNotNone(res2)
            self.assertEqual(res2[0], 'yaw_right')
            self.assertEqual(sent[-1][0], 'Key_D')

            # Turning off escape vector mode stops immediately
            assist._escape_vector_mode = False
            assist._last_pulse_s = None
            self.assertIsNone(assist.step_once())
        finally:
            assist.close()

    def test_resolve_steering_keys_ship_context_and_escape_aligned_callback(self):
        from elite_access.compass_align_assist import CompassAlignAssist, resolve_steering_keys
        from native.hubs.scaleform.models import CompassSnapshot

        # environment.read_bindings() stores ship preset under actions_by_context['ship'] without 'device' key
        bindings = {
            'actions': {
                'YawLeftButton': [{'key': 'Key_A', 'modifiers': []}],
            },
            'actions_by_context': {
                'general': {'YawLeftButton': [{'key': 'Key_A', 'modifiers': []}]},
                'ship': {
                    'PitchUpButton': [{'key': 'Key_U', 'modifiers': []}],
                    'PitchDownButton': [{'key': 'Key_J', 'modifiers': []}],
                    'YawLeftButton': [{'key': 'Key_Q', 'modifiers': []}],
                    'YawRightButton': [{'key': 'Key_E', 'modifiers': []}],
                },
            },
        }
        resolved = resolve_steering_keys(bindings)
        self.assertEqual(resolved['pitch_up'], ('Key_U', ()))
        self.assertEqual(resolved['pitch_down'], ('Key_J', ()))
        self.assertEqual(resolved['yaw_left'], ('Key_Q', ()))
        self.assertEqual(resolved['yaw_right'], ('Key_E', ()))

        # on_escape_aligned fires exactly once per escape_vector_mode session upon settling
        aligned_events = []
        now_ns = [30_000_000_000]
        assist = CompassAlignAssist(
            key_sender=lambda k, m, d: True,
            on_escape_aligned=lambda: aligned_events.append('aligned'),
            clock_ns=lambda: now_ns[0],
        )
        try:
            assist._escape_vector_mode = True
            dead_center = CompassSnapshot(
                active=True, in_front=True, prev_dir=2,
                vector=(0.0, 1.0, 0.0), azimuth_deg=0.5, elevation_deg=0.5,
                off_axis_deg=0.7, aligned=True, validated=True,
            )
            assist.update_compass(dead_center)
            self.assertIsNone(assist.step_once())
            self.assertEqual(len(aligned_events), 1)
            # Second step while still centered does not repeat announcement
            self.assertIsNone(assist.step_once())
            self.assertEqual(len(aligned_events), 1)
        finally:
            assist.close()

    def test_resolve_steering_keys_rejects_unconfirmed_and_nodevice_bindings(self):
        from elite_access.compass_align_assist import DEFAULT_STEERING_KEYS, resolve_steering_keys

        unconfirmed = {
            'confirmed': False,
            'actions_by_context': {
                'ship': {
                    'PitchUpButton': [{'key': 'Key_X', 'modifiers': []}],
                    'YawLeftButton': [{'key': 'Key_Z', 'modifiers': []}],
                },
            },
        }
        resolved_unconf = resolve_steering_keys(unconfirmed)
        self.assertEqual(resolved_unconf['pitch_up'], (DEFAULT_STEERING_KEYS['pitch_up'], ()))
        self.assertEqual(resolved_unconf['yaw_left'], (DEFAULT_STEERING_KEYS['yaw_left'], ()))

        confirmed_with_nodevice = {
            'confirmed': True,
            'actions_by_context': {
                'ship': {
                    'PitchUpButton': [{'key': '{NoDevice}', 'modifiers': []}, {'key': 'Key_U', 'modifiers': []}],
                    'YawLeftButton': [{'key': 'Key_Q', 'modifiers': []}],
                },
            },
        }
        resolved_conf = resolve_steering_keys(confirmed_with_nodevice)
        self.assertEqual(resolved_conf['pitch_up'], ('Key_U', ()))
        self.assertEqual(resolved_conf['yaw_left'], ('Key_Q', ()))

    def test_compass_align_close_clears_escape_vector_mode_uses_consistent_clock_and_parks_when_idle(self):
        import time as _t
        from elite_access.compass_align_assist import CompassAlignAssist, STALL_BACKOFF_S, STALL_LIMIT

        now_ns = [100_000_000_000]
        sent = []
        assist = CompassAlignAssist(
            key_sender=lambda k, m, d: (sent.append((k, m, d)) or True),
            clock_ns=lambda: now_ns[0],
        )
        try:
            # Verify stall backoff uses injected clock_ns consistently (not wall time.monotonic()).
            assist._enabled = True
            stuck = CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(0.0, 0.96, 0.27), azimuth_deg=0.0, elevation_deg=15.0,
                off_axis_deg=15.0, aligned=False, validated=True,
            )
            for _ in range(STALL_LIMIT + 1):
                assist.update_compass(stuck)
                assist.step_once()
                now_ns[0] += 300_000_000
            self.assertTrue(assist.status()['backing_off'])
            now_ns[0] += int((STALL_BACKOFF_S + 0.5) * 1_000_000_000)
            self.assertFalse(assist.status()['backing_off'])

            # Escape vector mode + close() must clear _escape_vector_mode = False.
            assist.set_escape_vector_mode(True)
            self.assertTrue(assist.status()['escape_vector_mode'])
        finally:
            assist.close()
        self.assertFalse(assist.status()['escape_vector_mode'])
        self.assertFalse(assist.status()['enabled'])

        # Idle parking: worker thread must NOT spin at 20 Hz when disabled.
        step_calls = []
        assist2 = CompassAlignAssist(key_sender=lambda k, m, d: True)
        orig_step = assist2.step_once
        def counting_step():
            step_calls.append(1)
            return orig_step()
        assist2.step_once = counting_step  # type: ignore[method-assign]
        try:
            assist2.set_enabled(True)
            assist2.set_enabled(False)
            _t.sleep(0.03)
            before = len(step_calls)
            _t.sleep(0.18)
            self.assertEqual(len(step_calls), before)
        finally:
            assist2.close()

    def test_spatial_beacon_disable_race_idle_parking_and_lazy_worker_init(self):
        import threading
        import time as _t

        # 1. Lazy init runs WAV synthesis & backend_factory on the worker thread, not the caller thread.
        caller_tid = threading.get_ident()
        factory_tids: list[int] = []
        created: list[_FakeHrtfBackend] = []
        ready = threading.Event()

        def tracking_factory(*, solid_wav, chime_wav):
            factory_tids.append(threading.get_ident())
            b = _FakeHrtfBackend(solid_wav=solid_wav, chime_wav=chime_wav)
            created.append(b)
            ready.set()
            return b

        lazy_beacon = SpatialCompassBeacon(backend_factory=tracking_factory, lazy_init=True)
        try:
            self.assertTrue(lazy_beacon.set_enabled(True))
            self.assertTrue(ready.wait(2.0), 'worker thread should lazily initialize backend')
            self.assertEqual(len(factory_tids), 1)
            self.assertNotEqual(factory_tids[0], caller_tid)
        finally:
            lazy_beacon.close()
        self.assertTrue(created[0].closed)

        # 2. Disable race serialization & idle parking when disabled and gain == 0.0.
        overlap_detected = []
        active_calls = [0]
        call_guard = threading.Lock()

        class _StrictBackend(_FakeHrtfBackend):
            def set_solid(self, position, gain, pitch_bend):
                with call_guard:
                    active_calls[0] += 1
                    if active_calls[0] > 1:
                        overlap_detected.append('set_solid')
                try:
                    _t.sleep(0.002)
                    super().set_solid(position, gain, pitch_bend)
                finally:
                    with call_guard:
                        active_calls[0] -= 1

        strict_created: list[_StrictBackend] = []
        beacon = SpatialCompassBeacon(
            backend_factory=lambda *, solid_wav, chime_wav: (
                strict_created.append(_StrictBackend(solid_wav=solid_wav, chime_wav=chime_wav)) or strict_created[-1]
            )
        )
        try:
            snap = CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(0.7, 0.714, 0.0), azimuth_deg=44.4, elevation_deg=0.0,
                off_axis_deg=44.4, aligned=False, validated=True,
            )
            for _ in range(5):
                beacon.set_enabled(True)
                beacon.update_compass(snap)
                _t.sleep(0.015)
                beacon.set_enabled(False)
                # After disable returns, final backend call must be silenced (0.0) with no concurrent overlap.
                self.assertEqual(strict_created[0].calls[-1][1], 0.0)
            self.assertEqual(overlap_detected, [])

            # While disabled and gain == 0.0, worker must park instead of spinning at 60 Hz!
            _t.sleep(0.03)
            calls_after_disable = len(strict_created[0].calls)
            _t.sleep(0.15)
            self.assertEqual(len(strict_created[0].calls), calls_after_disable)
        finally:
            beacon.close()

    def test_compass_align_default_clock_perf_counter_and_zero_start_settle(self):
        import time as _t
        from elite_access.compass_align_assist import CompassAlignAssist

        default_assist = CompassAlignAssist(key_sender=lambda k, m, d: True)
        self.assertIs(default_assist._clock_ns, _t.perf_counter_ns)
        default_assist.close()

        # Synthetic clock starting at 0 must NOT skip settle check after first pulse at t=0.
        now_ns = [0]
        sent = []
        assist = CompassAlignAssist(
            key_sender=lambda k, m, d: (sent.append((k, m, d)) or True),
            clock_ns=lambda: now_ns[0],
        )
        try:
            assist._enabled = True
            snap = CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(0.0, 0.96, 0.27), azimuth_deg=0.0, elevation_deg=15.0,
                off_axis_deg=15.0, aligned=False, validated=True,
            )
            assist.update_compass(snap)
            self.assertIsNotNone(assist.step_once())
            self.assertEqual(len(sent), 1)
            # Still inside settle gap at t=0.05s -> must NOT fire a second pulse immediately!
            now_ns[0] = 50_000_000
            self.assertIsNone(assist.step_once())
            self.assertEqual(len(sent), 1)
            # Past settle gap at t=0.25s -> fires next pulse cleanly.
            now_ns[0] = 250_000_000
            self.assertIsNotNone(assist.step_once())
            self.assertEqual(len(sent), 2)
        finally:
            assist.close()

    def test_cargo_scoop_align_pulse_is_gentler_and_tighter(self):
        from elite_access.compass_align_assist import (
            SCOOP_PITCH_PULSE_MAX_S,
            SCOOP_YAW_PULSE_MAX_S,
            compute_align_pulse,
        )

        # Within normal compass settle deadzone (4.5 deg) but outside cargo scoop deadzone (3.5 deg) -> pulses gently
        near_scoop = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            azimuth_deg=4.0, elevation_deg=0.0, off_axis_deg=4.0,
            aligned=False, validated=True, source='cargo_scoop', scoop_in_range=True,
        )
        normal_same = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            azimuth_deg=4.0, elevation_deg=0.0, off_axis_deg=4.0,
            aligned=False, validated=True, source='compass',
        )
        self.assertIsNone(compute_align_pulse(normal_same))
        pulse = compute_align_pulse(near_scoop)
        self.assertIsNotNone(pulse)
        self.assertEqual(pulse[0], 'yaw_right')
        self.assertLessEqual(pulse[1], SCOOP_YAW_PULSE_MAX_S)

        # Large scoop vertical offset stays gently capped at SCOOP_PITCH_PULSE_MAX_S
        far_scoop_pitch = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            azimuth_deg=2.0, elevation_deg=24.0, off_axis_deg=24.1,
            aligned=False, validated=True, source='cargo_scoop', scoop_in_range=False,
        )
        p_pitch = compute_align_pulse(far_scoop_pitch)
        self.assertIsNotNone(p_pitch)
        self.assertEqual(p_pitch[0], 'pitch_up')
        self.assertLessEqual(p_pitch[1], SCOOP_PITCH_PULSE_MAX_S)

        # Settled inside <= 1.6 deg stops cleanly; 2.2 deg still corrects gently for close-range scooping
        close_scoop = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            azimuth_deg=2.2, elevation_deg=0.0, off_axis_deg=2.2,
            aligned=False, validated=True, source='cargo_scoop', scoop_in_range=True,
        )
        self.assertIsNotNone(compute_align_pulse(close_scoop))

        settled_scoop = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            azimuth_deg=0.8, elevation_deg=-0.9, off_axis_deg=1.2,
            aligned=True, validated=True, source='cargo_scoop', scoop_in_range=True,
        )
        self.assertIsNone(compute_align_pulse(settled_scoop))

    def test_compass_align_pause_for_speech_and_out_of_cone_beacon_stays_pulsing(self):
        from elite_access.compass_align_assist import CompassAlignAssist

        now_ns = [1_000_000_000]
        sent = []
        assist = CompassAlignAssist(
            key_sender=lambda k, m, d: (sent.append((k, m, d)) or True),
            clock_ns=lambda: now_ns[0],
        )
        try:
            assist._enabled = True
            snap = CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(0.2, 0.98, 0.0), azimuth_deg=12.0, elevation_deg=0.0,
                off_axis_deg=12.0, aligned=False, validated=True,
                source='cargo_scoop', scoop_in_range=True,
            )
            assist.update_compass(snap)
            assist.pause_for_speech('속도 23 m/s, Encrypted Data Storage 518m')
            # During speech window (~2.4s for 38 chars), non-emergency SendInput defers so NVDA is never cut off.
            now_ns[0] += 1_500_000_000
            assist.update_compass(snap)
            self.assertIsNone(assist.step_once())
            self.assertEqual(len(sent), 0)
            # After speech window expires, alignment resumes cleanly.
            now_ns[0] += 1_100_000_000
            assist.update_compass(snap)
            self.assertIsNotNone(assist.step_once())
            self.assertEqual(len(sent), 1)
            # Short milestone callout ('100미터') pauses briefly (~0.63s) and resumes quickly.
            assist._last_pulse_s = None
            assist.pause_for_speech('100미터')
            now_ns[0] += 400_000_000
            assist.update_compass(snap)
            self.assertIsNone(assist.step_once())
            now_ns[0] += 400_000_000
            assist.update_compass(snap)
            self.assertIsNotNone(assist.step_once())
            self.assertEqual(len(sent), 2)
        finally:
            assist.close()

        # Out-of-cone CargoScoop snapshot keeps 3D beacon active in rear pulsing mode
        created: list[_FakeHrtfBackend] = []
        beacon = SpatialCompassBeacon(
            backend_factory=lambda *, solid_wav, chime_wav: (
                created.append(_FakeHrtfBackend(solid_wav=solid_wav, chime_wav=chime_wav)) or created[-1]
            ),
            lazy_init=False,
        )
        try:
            beacon.set_enabled(True)
            self.assertEqual(len(created), 1)
            ooc = CompassSnapshot(
                active=True, in_front=False, prev_dir=3,
                vector=(0.58, -0.5, 0.64), azimuth_deg=130.8, elevation_deg=40.0, off_axis_deg=120.0,
                aligned=False, validated=True, source='cargo_scoop',
                scoop_in_range=False, scoop_out_of_cone=True,
            )
            beacon.update_compass(ooc)
            self.assertTrue(beacon.status()['target_active'])
            self.assertFalse(beacon.status()['locked_aligned'])
        finally:
            beacon.close()

    def test_compass_align_planetary_mode_prevents_backflip_prefers_yaw_and_guards_steep_pitch(self):
        from elite_access.compass_align_assist import CompassAlignAssist, compute_align_pulse

        # 1. Escape-vector mode behind ship: deep space pitches up (normal), planetary YAWS instead (no backflip!)
        rear = CompassSnapshot(
            active=True, in_front=False, prev_dir=3,
            vector=(0.2, -0.95, 0.25), azimuth_deg=168.0, elevation_deg=15.0,
            off_axis_deg=160.0, aligned=False, validated=True,
        )
        p_space = compute_align_pulse(rear, full_360=True, orbital_active=False)
        self.assertIsNotNone(p_space)
        self.assertEqual(p_space[0], 'pitch_up')

        p_planet = compute_align_pulse(rear, full_360=True, orbital_active=True)
        self.assertIsNotNone(p_planet)
        self.assertIn(p_planet[0], ('yaw_left', 'yaw_right'))

        # 2. Front target near planet with both pitch & yaw error -> yaw FIRST (avoid 3D gimbal roll drift)
        front_both = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.18, 0.94, 0.28), azimuth_deg=11.0, elevation_deg=16.0,
            off_axis_deg=19.4, aligned=False, validated=True,
        )
        self.assertEqual(compute_align_pulse(front_both, orbital_active=False)[0], 'pitch_up')
        self.assertEqual(compute_align_pulse(front_both, orbital_active=True)[0], 'yaw_right')

        # 3. Orbital Cruise below -46 deg pitch blocks pitch_down toward -60 deg Too Steep drop!
        front_below = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 0.96, -0.28), azimuth_deg=0.0, elevation_deg=-16.0,
            off_axis_deg=16.0, aligned=False, validated=True,
        )
        self.assertIsNone(compute_align_pulse(
            front_below, orbital_active=True, orbital_pitch_deg=-48.0, supercruise=True,
        ))
        # At safe -30 deg orbital pitch, gentle pitch_down is still allowed.
        self.assertEqual(
            compute_align_pulse(
                front_below, orbital_active=True, orbital_pitch_deg=-30.0, supercruise=True,
            )[0],
            'pitch_down',
        )

        # 4. Orbital Cruise with orbital_hold_level=True blocks pitch_down at/below horizon (0 deg)
        #    while STILL aligning horizontal Yaw (prevents early Glide drop 300km short of port!)
        self.assertIsNone(compute_align_pulse(
            front_below, orbital_active=True, orbital_pitch_deg=0.0, supercruise=True, orbital_hold_level=True,
        ))
        front_below_yaw = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.18, 0.94, -0.28), azimuth_deg=11.0, elevation_deg=-16.0,
            off_axis_deg=19.4, aligned=False, validated=True,
        )
        self.assertEqual(
            compute_align_pulse(
                front_below_yaw, orbital_active=True, orbital_pitch_deg=0.0, supercruise=True, orbital_hold_level=True,
            )[0],
            'yaw_right',
        )
        # If nose is pitched UP (+15 deg) while hold_level=True, gentle pitch_down back toward horizon is allowed
        self.assertEqual(
            compute_align_pulse(
                front_below, orbital_active=True, orbital_pitch_deg=15.0, supercruise=True, orbital_hold_level=True,
            )[0],
            'pitch_down',
        )

        # 5. CompassAlignAssist threads orbital_active/orbital_pitch_deg/supercruise/orbital_hold_level through step_once()
        now_ns = [5_000_000_000]
        sent = []
        assist = CompassAlignAssist(
            key_sender=lambda k, m, d: (sent.append((k, m, d)) or True),
            clock_ns=lambda: now_ns[0],
        )
        try:
            assist._enabled = True
            assist.update_context(
                orbital_active=True, orbital_pitch_deg=-49.0, supercruise=True, orbital_hold_level=True,
            )
            assist.update_compass(front_below)
            self.assertIsNone(assist.step_once())
            self.assertEqual(sent, [])
            self.assertTrue(assist.status()['orbital_active'])
            self.assertTrue(assist.status()['orbital_hold_level'])
        finally:
            assist.close()

    def test_location_pointer_vector_direction_formatting_and_align_skip_ko_en(self):
        from elite_access.compass_align_assist import CompassAlignAssist
        from elite_access.i18n import use_language
        from native.hubs.scaleform.models import CompassSnapshot
        from native.hubs.scaleform.hud.compass_math import (
            format_compass_direction,
            location_pointer_vector_from_deg,
        )

        # Off-screen right-and-slightly-up (74.57 deg clockwise from 12 o'clock)
        vec, az, el, off, aligned = location_pointer_vector_from_deg(74.57, show_pointer=True)
        self.assertGreater(vec[0], 0.7)
        self.assertGreater(vec[2], 0.15)
        self.assertGreater(az, 40.0)
        self.assertGreater(el, 10.0)
        self.assertEqual(off, 55.0)
        self.assertFalse(aligned)

        # On-screen ahead (show_pointer=False) -> aligned straight forward
        vec_a, az_a, el_a, off_a, aligned_a = location_pointer_vector_from_deg(74.57, show_pointer=False)
        self.assertEqual(vec_a, (0.0, 1.0, 0.0))
        self.assertEqual((az_a, el_a, off_a), (0.0, 0.0, 0.0))
        self.assertTrue(aligned_a)

        off_snap = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            raw_x=7457, raw_y=1, vector=vec, azimuth_deg=az, elevation_deg=el,
            off_axis_deg=off, aligned=False, validated=True,
            source='location_pointer', target_name='Target',
        )
        on_snap = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            raw_x=7457, raw_y=0, vector=vec_a, azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
            source='location_pointer', target_name='Target',
        )
        with use_language('ko'):
            self.assertIn('Target', format_compass_direction(off_snap))
            self.assertIn('오른쪽', format_compass_direction(off_snap))
            self.assertIn('2시 방향', format_compass_direction(off_snap))
            self.assertIn('정면 시야 내', format_compass_direction(on_snap))
            self.assertIn('미세 보정', format_compass_direction(on_snap))
        with use_language('en'):
            self.assertIn('Target', format_compass_direction(off_snap))
            self.assertIn('right', format_compass_direction(off_snap))
            self.assertIn("2 o'clock", format_compass_direction(off_snap))
            self.assertIn('ahead in view', format_compass_direction(on_snap))
            self.assertIn('nudge', format_compass_direction(on_snap))

        # On-screen fine clock nudge without valid rotation (raw_x=-1) falls back cleanly.
        on_no_rot = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            raw_x=-1, raw_y=0, vector=vec_a, azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
            source='location_pointer', target_name='Target',
        )
        with use_language('ko'):
            self.assertEqual(format_compass_direction(on_no_rot), 'Target, 정면 시야 내, 전진하세요')
        with use_language('en'):
            self.assertEqual(format_compass_direction(on_no_rot), 'Target, ahead in view, fly straight')

        # Stale LocationPointer must fail closed (return None) when TargetData is visibly active
        # (e.g. Unshielded Drone or Megaship combat lock).
        from types import SimpleNamespace
        from unittest import mock

        lp_node = {'address': 0x301, 'owner_slot': 1, 'kind': 'container', 'own_visible': True}
        td_node = {'address': 0x302, 'owner_slot': 2, 'kind': 'container', 'own_visible': True}
        large_node = {
            'address': 0x300, 'owner_slot': 0, 'kind': 'container', 'own_visible': True,
            '_children': [lp_node, td_node],
        }
        fake_graph = SimpleNamespace(
            nodes={0x100: {'own_visible': True}},
            from_display=lambda addr, slot: {'as3': addr, 'display': addr, 'owner_slot': slot},
            menu=SimpleNamespace(children=lambda node: node.get('_children', [])),
        )

        def fake_cls(_g, obj, _c):
            return 'components::TargetData' if obj['as3'] == 0x302 else 'components::LocationPointer'

        from native.hubs.scaleform.hud import compass as compass_mod
        with mock.patch.object(compass_mod, '_read_reference_fast', return_value={'as3': 0x300, 'own_visible': True}), \
             mock.patch.object(compass_mod, '_display_node_for_ref', return_value=large_node), \
             mock.patch.object(compass_mod, '_cached_class_name', side_effect=fake_cls):
            self.assertIsNone(compass_mod._read_location_pointer(fake_graph, SimpleNamespace(), {'as3': 0x100}, 0x100, None))

        # CompassAlignAssist must never auto-pulse on location_pointer in normal mode.
        sent = []
        now_ns = [5_000_000_000]
        assist = CompassAlignAssist(
            key_sender=lambda k, m, d: (sent.append((k, m, d)) or True),
            clock_ns=lambda: now_ns[0],
        )
        try:
            assist._enabled = True
            assist.update_compass(off_snap)
            self.assertIsNone(assist.step_once())
            self.assertEqual(sent, [])
        finally:
            assist.close()

    def test_synthizer_context_reacquire_across_sessions_does_not_reinitialize(self):
        from elite_access.spatial_beacon import (
            SynthizerHrtfBackend,
            acquire_synthizer_context,
            release_synthizer_context,
            synth_ascending_two_tone,
            synth_thick_solid_tone,
        )
        from elite_access.proximity_beacon import (
            SynthizerProximityBackend,
            synth_proximity_caution_tick,
            synth_proximity_danger_tick,
        )

        # Simulate Session 1 acquiring & releasing Synthizer down to refcount 0,
        # followed by Session 2 creating both Spatial and Proximity backends in the same process.
        _sy1, _ctx1 = acquire_synthizer_context()
        release_synthizer_context()

        b_prox = SynthizerProximityBackend(
            caution_wav=synth_proximity_caution_tick(),
            danger_wav=synth_proximity_danger_tick(),
        )
        b_spatial = SynthizerHrtfBackend(
            solid_wav=synth_thick_solid_tone(),
            chime_wav=synth_ascending_two_tone(),
        )
        try:
            b_prox.play_tick(1)
            b_spatial.set_solid((0.0, 1.0, 0.0), 0.25, 1.0)
        finally:
            b_spatial.close()
            b_prox.close()

        # Simulate Session 3 re-acquiring again after all Session 2 backends closed.
        _sy3, _ctx3 = acquire_synthizer_context()
        release_synthizer_context()

    def test_release_synthizer_context_holds_lock_during_dec_ref_and_cleans_up_partial_init(self):
        import threading
        from unittest import mock
        from elite_access import spatial_beacon

        # 1. release_synthizer_context() must hold _SYNTHIZER_LOCK across dec_ref() so a
        #    concurrent acquire_synthizer_context() cannot open a second WASAPI Context mid-teardown.
        events: list[str] = []
        in_dec_ref = threading.Event()
        allow_finish = threading.Event()
        ctx2_created = threading.Event()
        lock_held_in_dec_ref: list[bool] = []
        ctx_counter = [0]

        class _Prop:
            def __init__(self, fail: bool = False) -> None:
                self._fail = fail
                self._value = None

            @property
            def value(self):
                return self._value

            @value.setter
            def value(self, v) -> None:
                if self._fail:
                    raise RuntimeError('context_setup_failed')
                self._value = v

        class _TrackedCtx:
            def __init__(self, cid: int, *, fail_orientation: bool = False) -> None:
                self.cid = cid
                self.default_panner_strategy = _Prop()
                self.position = _Prop()
                self.orientation = _Prop(fail=fail_orientation)
                self.dec_ref_count = 0

            def dec_ref(self) -> None:
                self.dec_ref_count += 1
                if self.cid == 1:
                    events.append('dec_ref_start')
                    lock_held_in_dec_ref.append(spatial_beacon._SYNTHIZER_LOCK.locked())
                    in_dec_ref.set()
                    allow_finish.wait(2.0)
                    events.append('dec_ref_end')

        fake_sy = mock.MagicMock()

        def make_ctx():
            ctx_counter[0] += 1
            cid = ctx_counter[0]
            events.append(f'ctx_create_{cid}')
            if cid == 2:
                ctx2_created.set()
            return _TrackedCtx(cid)

        fake_sy.Context.side_effect = make_ctx

        with mock.patch.dict('sys.modules', {'synthizer': fake_sy}), \
                mock.patch.object(spatial_beacon, '_SYNTHIZER_REFS', 0), \
                mock.patch.object(spatial_beacon, '_SYNTHIZER_MOD', None), \
                mock.patch.object(spatial_beacon, '_SYNTHIZER_CTX_REFS', 0), \
                mock.patch.object(spatial_beacon, '_SYNTHIZER_CTX', None), \
                mock.patch.object(spatial_beacon, '_SYNTHIZER_ATEXIT_REGISTERED', True):
            _sy1, ctx1 = spatial_beacon.acquire_synthizer_context()
            self.assertEqual(ctx1.cid, 1)

            t_rel = threading.Thread(target=spatial_beacon.release_synthizer_context)
            t_rel.start()
            self.assertTrue(in_dec_ref.wait(2.0))
            self.assertEqual(lock_held_in_dec_ref, [True])

            acquired_2: list[int] = []

            def _acquire_second():
                _sy2, ctx2 = spatial_beacon.acquire_synthizer_context()
                acquired_2.append(ctx2.cid)

            t_acq = threading.Thread(target=_acquire_second)
            t_acq.start()
            # Must NOT create a second Context while dec_ref() is still running!
            self.assertFalse(ctx2_created.wait(0.08))

            allow_finish.set()
            t_rel.join(2.0)
            t_acq.join(2.0)
            self.assertFalse(t_rel.is_alive())
            self.assertFalse(t_acq.is_alive())
            self.assertEqual(acquired_2, [2])
            self.assertEqual(events, ['ctx_create_1', 'dec_ref_start', 'dec_ref_end', 'ctx_create_2'])
            spatial_beacon.release_synthizer_context()
            self.assertIsNone(spatial_beacon._SYNTHIZER_CTX)
            self.assertEqual(spatial_beacon._SYNTHIZER_CTX_REFS, 0)
            self.assertEqual(spatial_beacon._SYNTHIZER_REFS, 0)

        # 2. Partial-init exception after Context() creation must dec_ref() the leaked Context
        #    and restore module refcounts cleanly.
        bad_ctx = _TrackedCtx(99, fail_orientation=True)
        fake_sy_bad = mock.MagicMock()
        fake_sy_bad.Context.return_value = bad_ctx
        with mock.patch.dict('sys.modules', {'synthizer': fake_sy_bad}), \
                mock.patch.object(spatial_beacon, '_SYNTHIZER_REFS', 0), \
                mock.patch.object(spatial_beacon, '_SYNTHIZER_MOD', None), \
                mock.patch.object(spatial_beacon, '_SYNTHIZER_CTX_REFS', 0), \
                mock.patch.object(spatial_beacon, '_SYNTHIZER_CTX', None), \
                mock.patch.object(spatial_beacon, '_SYNTHIZER_ATEXIT_REGISTERED', True):
            with self.assertRaises(RuntimeError):
                spatial_beacon.acquire_synthizer_context()
            self.assertEqual(bad_ctx.dec_ref_count, 1)
            self.assertIsNone(spatial_beacon._SYNTHIZER_CTX)
            self.assertEqual(spatial_beacon._SYNTHIZER_CTX_REFS, 0)
            self.assertEqual(spatial_beacon._SYNTHIZER_REFS, 0)

    def test_spatial_beacon_backend_error_halts_ticking_immediately(self):
        import time as _t

        class _FailingBackend(_FakeHrtfBackend):
            def __init__(self, *, solid_wav: bytes, chime_wav: bytes) -> None:
                super().__init__(solid_wav=solid_wav, chime_wav=chime_wav)
                self.fail_next = False
                self.attempts = 0

            def set_solid(self, position: tuple[float, float, float], gain: float, pitch_bend: float) -> None:
                self.attempts += 1
                if self.fail_next:
                    raise RuntimeError('wasapi_disconnected')
                super().set_solid(position, gain, pitch_bend)

        created: list[_FailingBackend] = []
        beacon = SpatialCompassBeacon(
            backend_factory=lambda *, solid_wav, chime_wav: (
                created.append(_FailingBackend(solid_wav=solid_wav, chime_wav=chime_wav)) or created[-1]
            ),
            lazy_init=False,
        )
        try:
            self.assertTrue(beacon.set_enabled(True))
            backend = created[0]
            off = CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(0.6, 0.8, 0.0), azimuth_deg=36.9, elevation_deg=0.0,
                off_axis_deg=36.9, aligned=False, validated=True,
            )
            beacon.update_compass(off)
            for _ in range(6):
                beacon.step_once()
            self.assertGreater(beacon.status()['gain'], 0.2)

            with beacon._lock:
                beacon._pending_chime = True
            backend.fail_next = True
            beacon.step_once()

            st = beacon.status()
            self.assertFalse(beacon.enabled)
            self.assertEqual(st['backend_error'], 'RuntimeError')
            self.assertEqual(st['gain'], 0.0)
            with beacon._lock:
                self.assertFalse(beacon._pending_chime)
                self.assertFalse(beacon._locked_aligned)
                self.assertFalse(beacon._should_tick_locked())

            attempts_after_error = backend.attempts
            for _ in range(5):
                beacon.step_once()
            _t.sleep(0.08)
            self.assertEqual(backend.attempts, attempts_after_error)
            self.assertFalse(beacon.set_enabled(True))
        finally:
            beacon.close()

    def test_abeam_hysteresis_rear_pitch_scale_and_update_context_preserves_gui_focus(self):
        from elite_access.spatial_beacon import REAR_PITCH_SCALE

        self.assertAlmostEqual(REAR_PITCH_SCALE, 0.92, places=4)
        created: list[_FakeHrtfBackend] = []
        beacon = SpatialCompassBeacon(
            backend_factory=lambda *, solid_wav, chime_wav: (
                created.append(_FakeHrtfBackend(solid_wav=solid_wav, chime_wav=chime_wav)) or created[-1]
            ),
            lazy_init=False,
        )
        try:
            beacon.set_enabled(True)
            # Establish front hemisphere cleanly (vy > 0.045), then oscillate around abeam (vy = +-0.03)
            front = CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(0.95, 0.312, 0.0), azimuth_deg=71.8, elevation_deg=0.0,
                off_axis_deg=71.8, aligned=False, validated=True,
            )
            beacon.update_compass(front)
            self.assertTrue(beacon._target_in_front)
            jitter_rear = CompassSnapshot(
                active=True, in_front=False, prev_dir=3,
                vector=(0.999, -0.03, 0.0), azimuth_deg=91.7, elevation_deg=0.0,
                off_axis_deg=91.7, aligned=False, validated=True,
            )
            beacon.update_compass(jitter_rear)
            self.assertTrue(beacon._target_in_front)
            # Clear crossing past -0.045 switches to rear hemisphere
            clear_rear = CompassSnapshot(
                active=True, in_front=False, prev_dir=3,
                vector=(0.995, -0.10, 0.0), azimuth_deg=95.7, elevation_deg=0.0,
                off_axis_deg=95.7, aligned=False, validated=True,
            )
            beacon.update_compass(clear_rear)
            self.assertFalse(beacon._target_in_front)

            # Rear pitch contrast preserved (up=+30 vs down=-30 distinct after REAR_PITCH_SCALE=0.92)
            up_rear = CompassSnapshot(
                active=True, in_front=False, prev_dir=3,
                vector=(0.0, -0.866, 0.5), azimuth_deg=180.0, elevation_deg=30.0,
                off_axis_deg=150.0, aligned=False, validated=True,
            )
            beacon.update_compass(up_rear)
            for _ in range(15):
                beacon.step_once()
            pitch_up = created[0].calls[-1][2]
            dn_rear = CompassSnapshot(
                active=True, in_front=False, prev_dir=3,
                vector=(0.0, -0.866, -0.5), azimuth_deg=180.0, elevation_deg=-30.0,
                off_axis_deg=150.0, aligned=False, validated=True,
            )
            beacon.update_compass(dn_rear)
            for _ in range(15):
                beacon.step_once()
            pitch_dn = created[0].calls[-1][2]
            self.assertGreater(pitch_up, 1.05)
            self.assertLess(pitch_dn, 0.80)

            # _UNSET sentinel: update_context(docked=False) must NOT clobber active gui_focus=2
            beacon.update_context(gui_focus=2)
            beacon.update_context(docked=False)
            with beacon._lock:
                self.assertEqual(beacon._gui_focus, 2)
        finally:
            beacon.close()


if __name__ == '__main__':
    unittest.main()
