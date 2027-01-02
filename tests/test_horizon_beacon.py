"""Unit tests for HorizonAudioBeacon (1A guidance panning + 2A level fadeout) and Synthizer refcounting."""
from __future__ import annotations

import io
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import wave

from elite_access import spatial_beacon
from elite_access.horizon_beacon import (
    HORIZON_BASE_HZ,
    HorizonAudioBeacon,
    compute_pitch_guidance_bend,
    compute_roll_guidance_pan,
    synth_level_chime,
    synth_soft_sine_tone,
    synth_terrain_ready_chime,
)


class _FakeHorizonBackend:
    def __init__(self, *, sine_wav: bytes, chime_wav: bytes, terrain_wav: bytes = b'') -> None:
        self.sine_wav = sine_wav
        self.chime_wav = chime_wav
        self.terrain_wav = terrain_wav
        self.calls: list[tuple[float, float, float]] = []
        self.chimes = 0
        self.terrain_chimes = 0
        self.closed = False

    def set_tone(self, pan: float, gain: float, pitch_bend: float) -> None:
        self.calls.append((pan, gain, pitch_bend))

    def play_level_chime(self) -> None:
        self.chimes += 1

    def play_terrain_ready_chime(self) -> None:
        self.terrain_chimes += 1

    def close(self) -> None:
        self.closed = True


class HorizonBeaconTests(unittest.TestCase):
    def test_wav_synthesis_produces_valid_mono_pcm(self):
        for wav_bytes in (synth_soft_sine_tone(HORIZON_BASE_HZ), synth_level_chime(), synth_terrain_ready_chime()):
            with wave.open(io.BytesIO(wav_bytes), 'rb') as wf:
                self.assertEqual(wf.getnchannels(), 1)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertEqual(wf.getframerate(), 44100)
                self.assertGreater(wf.getnframes(), 4000)

    def test_roll_guidance_pan_1a_direction_monotonicity_and_inverted_safety(self):
        # Level deadzone -> dead center
        self.assertEqual(compute_roll_guidance_pan(0.0), 0.0)
        self.assertEqual(compute_roll_guidance_pan(2.9), 0.0)
        self.assertEqual(compute_roll_guidance_pan(-3.0), 0.0)

        # 1A Guidance: banked right (+roll) -> roll LEFT -> panned LEFT (< 0)
        p10 = compute_roll_guidance_pan(10.0)
        p45 = compute_roll_guidance_pan(45.0)
        p90 = compute_roll_guidance_pan(90.0)
        self.assertLess(p10, -0.15)
        self.assertLess(p45, p10)
        self.assertAlmostEqual(p90, -1.0, places=4)

        # Banked left (-roll) -> roll RIGHT -> panned RIGHT (> 0)
        self.assertAlmostEqual(compute_roll_guidance_pan(-45.0), -p45, places=4)
        self.assertAlmostEqual(compute_roll_guidance_pan(-90.0), 1.0, places=4)

        # Inverted hemisphere (|roll| > 90) NEVER collapses back to 0 at 180 deg!
        self.assertAlmostEqual(compute_roll_guidance_pan(176.7), -1.0, places=4)
        self.assertAlmostEqual(compute_roll_guidance_pan(180.0), -1.0, places=4)
        self.assertAlmostEqual(compute_roll_guidance_pan(-175.0), 1.0, places=4)

    def test_pitch_guidance_bend_direction_and_custom_target(self):
        self.assertEqual(compute_pitch_guidance_bend(0.0), 1.0)
        self.assertGreater(compute_pitch_guidance_bend(30.0), 1.15)
        self.assertLess(compute_pitch_guidance_bend(-30.0), 0.90)
        # Custom glide target pitch (-35 deg)
        self.assertEqual(compute_pitch_guidance_bend(-35.0, target_pitch_deg=-35.0), 1.0)
        self.assertGreater(compute_pitch_guidance_bend(-10.0, target_pitch_deg=-35.0), 1.1)

    def test_level_fadeout_chime_hysteresis_and_safety_silence_gates(self):
        created: list[_FakeHorizonBackend] = []

        def _factory(**kwargs):
            b = _FakeHorizonBackend(**kwargs)
            created.append(b)
            return b

        beacon = HorizonAudioBeacon(backend_factory=_factory, lazy_init=False)
        # Drive deterministic synthetic now_ns via step_once() without the background
        # thread calling step_once(now_ns=time.monotonic_ns()) and clearing pending chimes as stale.
        beacon._ensure_thread_locked = lambda: None
        try:
            self.assertTrue(beacon.set_enabled(True))
            self.assertEqual(len(created), 1)
            backend = created[0]

            # 1. Inverted & nose-down (matches live Dromi 3a capture!)
            t_ns = 1_000_000_000
            beacon.update_orbital(SimpleNamespace(active=True, pitch_deg=-10.7, roll_deg=176.7), now_ns=t_ns)
            for _ in range(15):
                beacon.step_once(now_ns=t_ns)
            pan, gain, pitch = backend.calls[-1]
            self.assertLess(pan, -0.9)
            self.assertGreater(gain, 0.05)
            self.assertLess(pitch, 0.96)
            self.assertTrue(beacon.status()['inverted'])
            self.assertEqual(backend.chimes, 0)

            # 2. Level out within +-3 deg -> 2A fires chime ONCE and fades gain to 0
            t_ns += 200_000_000
            beacon.update_orbital(SimpleNamespace(active=True, pitch_deg=1.2, roll_deg=-1.8), now_ns=t_ns)
            for _ in range(30):
                beacon.step_once(now_ns=t_ns)
            self.assertEqual(backend.chimes, 1)
            self.assertTrue(beacon.status()['is_level'])
            self.assertEqual(backend.calls[-1][1], 0.0)

            # 3. Hysteresis: slight 4.0 deg drift stays silent; 6.5 deg wakes tone again
            t_ns += 200_000_000
            beacon.update_orbital(SimpleNamespace(active=True, pitch_deg=4.0, roll_deg=0.5), now_ns=t_ns)
            beacon.step_once(now_ns=t_ns)
            self.assertTrue(beacon.status()['is_level'])
            self.assertEqual(backend.calls[-1][1], 0.0)

            t_ns += 200_000_000
            beacon.update_orbital(SimpleNamespace(active=True, pitch_deg=0.0, roll_deg=-18.0), now_ns=t_ns)
            for _ in range(12):
                beacon.step_once(now_ns=t_ns)
            self.assertFalse(beacon.status()['is_level'])
            self.assertGreater(backend.calls[-1][0], 0.2)
            self.assertGreater(backend.calls[-1][1], 0.2)

            # 4. Safety silence gates (panel open, landed, stale)
            beacon.update_context(gui_focus=1)
            for _ in range(30):
                beacon.step_once(now_ns=t_ns)
            self.assertEqual(backend.calls[-1][1], 0.0)

            beacon.update_context(gui_focus=0, landed=True)
            for _ in range(10):
                beacon.step_once(now_ns=t_ns)
            self.assertEqual(backend.calls[-1][1], 0.0)

            beacon.update_context(landed=False)
            # Stale (> 2.5s) must stay silent
            beacon.step_once(now_ns=t_ns + 3_000_000_000)
            self.assertEqual(backend.calls[-1][1], 0.0)
        finally:
            beacon.close()
        self.assertTrue(created[0].closed)

    def test_synthizer_refcount_initializes_once_and_survives_zero_ref_reacquire(self):
        fake_sy = MagicMock()
        with patch.dict('sys.modules', {'synthizer': fake_sy}):
            with patch.object(spatial_beacon, '_SYNTHIZER_REFS', 0), \
                    patch.object(spatial_beacon, '_SYNTHIZER_MOD', None):
                s1 = spatial_beacon.acquire_synthizer()
                s2 = spatial_beacon.acquire_synthizer()
                self.assertIs(s1, fake_sy)
                self.assertIs(s2, fake_sy)
                self.assertEqual(fake_sy.initialize.call_count, 1)
                spatial_beacon.release_synthizer()
                spatial_beacon.release_synthizer()
                # Synthizer C++ forbids mid-process shutdown + re-init; keep initialized until process exit.
                self.assertEqual(fake_sy.shutdown.call_count, 0)
                s3 = spatial_beacon.acquire_synthizer()
                self.assertIs(s3, fake_sy)
                self.assertEqual(fake_sy.initialize.call_count, 1)
                spatial_beacon.release_synthizer()
                spatial_beacon._shutdown_synthizer_at_exit()
                self.assertEqual(fake_sy.shutdown.call_count, 1)

    def test_shared_synthizer_context_created_once_and_freed_only_when_last_beacon_closes(self):
        fake_ctx = MagicMock()
        fake_sy = MagicMock()
        fake_sy.Context.return_value = fake_ctx
        with patch.dict('sys.modules', {'synthizer': fake_sy}):
            with patch.object(spatial_beacon, '_SYNTHIZER_REFS', 0), \
                    patch.object(spatial_beacon, '_SYNTHIZER_MOD', None), \
                    patch.object(spatial_beacon, '_SYNTHIZER_CTX_REFS', 0), \
                    patch.object(spatial_beacon, '_SYNTHIZER_CTX', None):
                sy1, ctx1 = spatial_beacon.acquire_synthizer_context()
                sy2, ctx2 = spatial_beacon.acquire_synthizer_context()
                self.assertIs(sy1, fake_sy)
                self.assertIs(sy2, fake_sy)
                self.assertIs(ctx1, fake_ctx)
                self.assertIs(ctx2, fake_ctx)
                # Exactly ONE Context() opened across both beacons (prevents Windows WASAPI lockout!)
                self.assertEqual(fake_sy.Context.call_count, 1)
                self.assertEqual(fake_sy.initialize.call_count, 1)

                spatial_beacon.release_synthizer_context()
                self.assertEqual(fake_ctx.dec_ref.call_count, 0)
                self.assertEqual(fake_sy.shutdown.call_count, 0)

                spatial_beacon.release_synthizer_context()
                self.assertEqual(fake_ctx.dec_ref.call_count, 1)
                # Mid-process release frees Context cleanly without shutting down Synthizer library.
                self.assertEqual(fake_sy.shutdown.call_count, 0)

                # Re-acquiring in a new session reopens a fresh Context without calling initialize() again.
                sy3, ctx3 = spatial_beacon.acquire_synthizer_context()
                self.assertIs(sy3, fake_sy)
                self.assertIs(ctx3, fake_ctx)
                self.assertEqual(fake_sy.Context.call_count, 2)
                self.assertEqual(fake_sy.initialize.call_count, 1)
                spatial_beacon.release_synthizer_context()
                self.assertEqual(fake_ctx.dec_ref.call_count, 2)

    def test_notify_terrain_ready_fires_even_when_level_or_tone_disabled_and_obeys_silence_gates(self):
        created: list[_FakeHorizonBackend] = []

        def _factory(**kwargs):
            b = _FakeHorizonBackend(**kwargs)
            created.append(b)
            return b

        # Even with continuous horizon tone disabled, flat-terrain chime fires when cockpit context allows.
        beacon = HorizonAudioBeacon(backend_factory=_factory, lazy_init=False)
        # Drive deterministic synthetic now_ns via step_once() without the background
        # thread calling step_once(now_ns=time.monotonic_ns()) and clearing pending chimes as stale.
        beacon._ensure_thread_locked = lambda: None
        try:
            t_ns = 1_000_000_000
            beacon.notify_terrain_ready()
            beacon.step_once(now_ns=t_ns)
            self.assertEqual(len(created), 1)
            self.assertEqual(created[0].terrain_chimes, 1)
            self.assertEqual(beacon.status()['terrain_chime_count'], 1)
            # One-shot: subsequent step does not re-fire.
            beacon.step_once(now_ns=t_ns + 50_000_000)
            self.assertEqual(created[0].terrain_chimes, 1)

            # Panel open or landed must suppress terrain chime.
            beacon.update_context(gui_focus=1)
            beacon.notify_terrain_ready()
            beacon.step_once(now_ns=t_ns + 100_000_000)
            self.assertEqual(created[0].terrain_chimes, 1)

            beacon.update_context(gui_focus=0, landed=True)
            beacon.notify_terrain_ready()
            beacon.step_once(now_ns=t_ns + 150_000_000)
            self.assertEqual(created[0].terrain_chimes, 1)
        finally:
            beacon.close()

    def test_horizon_beacon_backend_error_halts_ticking_and_clears_pending_chimes(self):
        import time as _t

        class _FailingHorizonBackend(_FakeHorizonBackend):
            def __init__(self, **kwargs) -> None:
                super().__init__(**kwargs)
                self.fail_next = False
                self.attempts = 0

            def set_tone(self, pan: float, gain: float, pitch_bend: float) -> None:
                self.attempts += 1
                if self.fail_next:
                    raise RuntimeError('horizon_device_lost')
                super().set_tone(pan, gain, pitch_bend)

        created: list[_FailingHorizonBackend] = []
        beacon = HorizonAudioBeacon(
            backend_factory=lambda **kw: (created.append(_FailingHorizonBackend(**kw)) or created[-1]),
            lazy_init=False,
        )
        try:
            self.assertTrue(beacon.set_enabled(True))
            backend = created[0]
            t_ns = 1_000_000_000
            beacon.update_orbital(SimpleNamespace(active=True, pitch_deg=-15.0, roll_deg=35.0), now_ns=t_ns)
            for _ in range(8):
                beacon.step_once(now_ns=t_ns)
            self.assertGreater(beacon.status()['gain'], 0.15)

            beacon.notify_terrain_ready()
            with beacon._lock:
                beacon._pending_chime = True
            backend.fail_next = True
            beacon.step_once(now_ns=t_ns)

            st = beacon.status()
            self.assertFalse(beacon.enabled)
            self.assertEqual(st['backend_error'], 'RuntimeError')
            self.assertEqual(st['gain'], 0.0)
            with beacon._lock:
                self.assertFalse(beacon._pending_chime)
                self.assertFalse(beacon._pending_terrain_chime)
                self.assertFalse(beacon._should_tick_locked())

            attempts_after_error = backend.attempts
            for _ in range(5):
                beacon.step_once(now_ns=t_ns)
            _t.sleep(0.08)
            self.assertEqual(backend.attempts, attempts_after_error)
            self.assertFalse(beacon.set_enabled(True))
        finally:
            beacon.close()

    def test_horizon_beacon_update_context_skips_notify_when_unchanged(self):
        beacon = HorizonAudioBeacon(backend_factory=_FakeHorizonBackend, lazy_init=True)
        try:
            with patch.object(beacon._cond, 'notify_all', wraps=beacon._cond.notify_all) as mock_notify:
                # Default state is docked=False, landed=False, gui_focus=0, dashboard_open=False, foreground=True.
                beacon.update_context(
                    docked=False, landed=False, gui_focus=0, dashboard_open=False, foreground=True,
                )
                self.assertEqual(mock_notify.call_count, 0)

                beacon.update_context(gui_focus=2)
                self.assertEqual(mock_notify.call_count, 1)

                # Repeating the same context does not wake the worker thread.
                beacon.update_context(
                    docked=False, landed=False, gui_focus=2, dashboard_open=False, foreground=True,
                )
                self.assertEqual(mock_notify.call_count, 1)

                beacon.update_context(gui_focus=0)
                self.assertEqual(mock_notify.call_count, 2)

                # set_target_pitch skips notify when unchanged.
                beacon.set_target_pitch(0.0)
                self.assertEqual(mock_notify.call_count, 2)
                beacon.set_target_pitch(-30.0)
                self.assertEqual(mock_notify.call_count, 3)
                beacon.set_target_pitch(-30.0)
                self.assertEqual(mock_notify.call_count, 3)
        finally:
            beacon.close()

    def test_horizon_pitch_guidance_band_inverted_hysteresis_suspended_and_gui_focus_sentinel(self):
        created: list[_FakeHorizonBackend] = []
        beacon = HorizonAudioBeacon(
            backend_factory=lambda **kw: (created.append(_FakeHorizonBackend(**kw)) or created[-1]),
            lazy_init=False,
        )
        beacon._ensure_thread_locked = lambda: None
        try:
            self.assertTrue(beacon.set_enabled(True))
            t_ns = 1_000_000_000
            # Continuous pan ramp has no step discontinuity at 3.0 deg
            self.assertLess(abs(compute_roll_guidance_pan(3.01)), 0.02)
            # Symmetric semitone pitch bend
            up = compute_pitch_guidance_bend(20.0)
            dn = compute_pitch_guidance_bend(-20.0)
            self.assertAlmostEqual(up * dn, 1.0, places=6)

            # Glide safe pitch band (-46..-12): -30 is level/silent, -52 wakes lower tone, -6 wakes higher tone
            beacon.set_pitch_guidance(-30.0, band_min_deg=-46.0, band_max_deg=-12.0)
            beacon.update_orbital(SimpleNamespace(active=True, pitch_deg=-30.0, roll_deg=0.0), now_ns=t_ns)
            self.assertTrue(beacon.status()['is_level'])
            self.assertEqual(beacon.status()['pitch_band'], (-46.0, -12.0))
            self.assertEqual(compute_pitch_guidance_bend(-30.0, pitch_band=(-46.0, -12.0)), 1.0)
            self.assertLess(compute_pitch_guidance_bend(-52.0, pitch_band=(-46.0, -12.0)), 0.95)
            self.assertGreater(compute_pitch_guidance_bend(-6.0, pitch_band=(-46.0, -12.0)), 1.05)

            # Switching target pitch re-evaluates _is_level immediately (no stale silence!)
            beacon.set_pitch_guidance(0.0)
            self.assertFalse(beacon.status()['is_level'])

            # Inverted +-180 deg hysteresis keeps recovery pan side steady across +179 -> -179 flip
            beacon.update_orbital(SimpleNamespace(active=True, pitch_deg=0.0, roll_deg=179.0), now_ns=t_ns)
            pan1, _, _, _ = beacon._compute_targets_locked(t_ns)
            self.assertEqual(pan1, -1.0)
            beacon.update_orbital(SimpleNamespace(active=True, pitch_deg=0.0, roll_deg=-179.0), now_ns=t_ns)
            pan2, _, _, _ = beacon._compute_targets_locked(t_ns)
            self.assertEqual(pan2, -1.0)

            # _UNSET sentinel: update_context(docked=False) must NOT clobber gui_focus=2
            beacon.update_context(gui_focus=2)
            beacon.update_context(docked=False)
            with beacon._lock:
                self.assertEqual(beacon._gui_focus, 2)
            beacon.update_context(gui_focus=0)

            # suspended=True silences tone and clears pending chimes (SCA / normal-space auto-dock)
            beacon.update_context(suspended=True)
            beacon.notify_terrain_ready()
            beacon.step_once(now_ns=t_ns)
            self.assertTrue(beacon.status()['suspended'])
            self.assertEqual(created[0].terrain_chimes, 0)
            with beacon._lock:
                self.assertFalse(beacon._context_allows_locked())
        finally:
            beacon.close()


if __name__ == '__main__':
    unittest.main()
