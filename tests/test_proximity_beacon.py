"""Unit tests for the non-verbal Synthizer proximity tick/tone audio beacon."""
from __future__ import annotations

import io
import math
import struct
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import wave

from elite_access import proximity_beacon as pb
from elite_access.proximity_beacon import (
    PROX_CAUTION_GAIN,
    PROX_CAUTION_PERIOD_S,
    PROX_DANGER_GAIN,
    PROX_DANGER_PERIOD_S,
    ProximityAudioBeacon,
    SynthizerProximityBackend,
    synth_proximity_caution_tick,
    synth_proximity_danger_tick,
)


def _decode_pcm16(wav_bytes: bytes) -> tuple[int, list[float]]:
    with wave.open(io.BytesIO(wav_bytes), 'rb') as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    count = len(raw) // 2
    vals = [s / 32767.0 for s in struct.unpack(f'<{count}h', raw)]
    return sr, vals


def _zero_crossings(samples: list[float]) -> int:
    crossings = 0
    for a, b in zip(samples, samples[1:]):
        if (a <= 0.0 < b) or (b <= 0.0 < a):
            crossings += 1
    return crossings


class _FakeProp:
    def __init__(self, initial=None) -> None:
        self.value = initial


class _FakeBuffer:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.released = False

    def dec_ref(self) -> None:
        self.released = True


class _FakeGenerator:
    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self.buffer = _FakeProp(None)
        self.pitch_bend = _FakeProp(1.0)
        self.released = False

    def dec_ref(self) -> None:
        self.released = True


class _FakeScalarSource:
    def __init__(self, ctx, *, panning_scalar: float = 0.0) -> None:
        self.ctx = ctx
        self.panning_scalar = _FakeProp(panning_scalar)
        self.gain = _FakeProp(1.0)
        self.generators: list[_FakeGenerator] = []
        self.released = False

    def add_generator(self, gen: _FakeGenerator) -> None:
        self.generators.append(gen)

    def remove_generator(self, gen: _FakeGenerator) -> None:
        if gen in self.generators:
            self.generators.remove(gen)

    def dec_ref(self) -> None:
        self.released = True


class _FakeSynthizerModule:
    def __init__(self) -> None:
        self.buffers: list[_FakeBuffer] = []
        self.sources: list[_FakeScalarSource] = []
        self.generators: list[_FakeGenerator] = []

        class _BufferCls:
            @staticmethod
            def from_encoded_data(data: bytes) -> _FakeBuffer:
                b = _FakeBuffer(data)
                self.buffers.append(b)
                return b

        self.Buffer = _BufferCls

    def ScalarPannedSource(self, ctx, *, panning_scalar: float = 0.0) -> _FakeScalarSource:
        src = _FakeScalarSource(ctx, panning_scalar=panning_scalar)
        self.sources.append(src)
        return src

    def BufferGenerator(self, ctx) -> _FakeGenerator:
        gen = _FakeGenerator(ctx)
        self.generators.append(gen)
        return gen


class _FakeBackend:
    def __init__(self, *, caution_wav: bytes, danger_wav: bytes) -> None:
        self.caution_wav = caution_wav
        self.danger_wav = danger_wav
        self.ticks: list[int] = []
        self.silence_calls = 0
        self.closed = False

    def play_tick(self, level: int) -> None:
        self.ticks.append(level)

    def silence(self) -> None:
        self.silence_calls += 1

    def close(self) -> None:
        self.closed = True


class ProximityBeaconTests(unittest.TestCase):
    def test_caution_and_danger_waveforms_are_valid_distinct_non_fatiguing_mono_wavs(self):
        caution_wav = synth_proximity_caution_tick()
        danger_wav = synth_proximity_danger_tick()
        self.assertNotEqual(caution_wav, danger_wav)

        sr_c, pcm_c = _decode_pcm16(caution_wav)
        sr_d, pcm_d = _decode_pcm16(danger_wav)
        self.assertEqual(sr_c, 44100)
        self.assertEqual(sr_d, 44100)
        self.assertGreater(len(pcm_c), 3000)
        self.assertGreater(len(pcm_d), len(pcm_c))

        # Balanced peaks (gentle non-fatiguing headroom)
        self.assertLessEqual(max(abs(v) for v in pcm_c), 0.62)
        self.assertLessEqual(max(abs(v) for v in pcm_d), 0.72)
        # Soft onset: first 1ms has very low amplitude (zero click)
        self.assertLess(max(abs(v) for v in pcm_c[:20]), 0.12)
        self.assertLess(max(abs(v) for v in pcm_d[:20]), 0.15)
        # Danger tick has noticeably higher frequency density than caution tick
        zc_rate_c = _zero_crossings(pcm_c[:2000]) / (2000 / sr_c)
        zc_rate_d = _zero_crossings(pcm_d[:2000]) / (2000 / sr_d)
        self.assertGreater(zc_rate_d, zc_rate_c * 1.35)

    def test_synthizer_backend_uses_injectable_factory_and_cleans_up_silently(self):
        now = [10.0]
        fake_sy = _FakeSynthizerModule()
        fake_ctx = object()

        backend = SynthizerProximityBackend(
            caution_wav=synth_proximity_caution_tick(),
            danger_wav=synth_proximity_danger_tick(),
            _synthizer_factory=lambda: (fake_sy, fake_ctx),
            _clock=lambda: now[0],
        )
        self.assertEqual(len(fake_sy.buffers), 2)

        # Level 1 plays centered caution buffer at caution gain
        backend.play_tick(1)
        self.assertEqual(len(fake_sy.sources), 1)
        src1 = fake_sy.sources[0]
        self.assertEqual(src1.panning_scalar.value, 0.0)
        self.assertAlmostEqual(src1.gain.value, PROX_CAUTION_GAIN)
        self.assertIs(fake_sy.generators[0].buffer.value, fake_sy.buffers[0])

        # Level 2 plays danger buffer at danger gain; earlier expired source is reaped
        now[0] = 10.5
        backend.play_tick(2)
        self.assertTrue(src1.released)
        self.assertEqual(len(fake_sy.sources), 2)
        src2 = fake_sy.sources[1]
        self.assertAlmostEqual(src2.gain.value, PROX_DANGER_GAIN)
        self.assertIs(fake_sy.generators[1].buffer.value, fake_sy.buffers[1])

        # Immediate silence zeros gain and releases active source
        backend.silence()
        self.assertEqual(src2.gain.value, 0.0)
        self.assertTrue(src2.released)

        backend.close()
        self.assertTrue(all(b.released for b in fake_sy.buffers))
        # Idempotent second close
        backend.close()

    def test_default_backend_acquires_and_releases_shared_global_synthizer_context(self):
        fake_sy = _FakeSynthizerModule()
        fake_ctx = object()
        with mock.patch.object(pb, 'acquire_synthizer_context', return_value=(fake_sy, fake_ctx)) as acq, \
             mock.patch.object(pb, 'release_synthizer_context') as rel:
            backend = SynthizerProximityBackend(
                caution_wav=synth_proximity_caution_tick(),
                danger_wav=synth_proximity_danger_tick(),
            )
            self.assertEqual(acq.call_count, 1)
            backend.play_tick(1)
            backend.close()
            self.assertEqual(rel.call_count, 1)
            # Second close must NOT double-release global refcount
            backend.close()
            self.assertEqual(rel.call_count, 1)

    def test_beacon_cadence_escalation_impact_and_immediate_silence(self):
        now = [100.0]
        created: list[_FakeBackend] = []

        def factory(*, caution_wav: bytes, danger_wav: bytes) -> _FakeBackend:
            b = _FakeBackend(caution_wav=caution_wav, danger_wav=danger_wav)
            created.append(b)
            return b

        beacon = ProximityAudioBeacon(
            enabled=True,
            backend_factory=factory,
            _clock=lambda: now[0],
        )
        try:
            # Inactive on startup -> no ticks
            self.assertFalse(beacon.step_once())
            self.assertEqual(beacon.status()['level'], 0)
            self.assertFalse(beacon.status()['active'])

            # Enter Level 1 caution -> fires immediately, then every ~0.68s
            beacon.update_proximity(1)
            self.assertTrue(beacon.step_once())
            self.assertEqual(created[0].ticks, [1])
            now[0] += 0.40
            self.assertFalse(beacon.step_once())
            now[0] += PROX_CAUTION_PERIOD_S - 0.40
            self.assertTrue(beacon.step_once())
            self.assertEqual(created[0].ticks, [1, 1])

            # Escalate Level 1 -> Level 2 -> fires IMMEDIATELY without waiting 0.68s, then every ~0.24s
            now[0] += 0.05
            beacon.update_proximity(2)
            self.assertTrue(beacon.step_once())
            self.assertEqual(created[0].ticks, [1, 1, 2])
            now[0] += 0.12
            self.assertFalse(beacon.step_once())
            now[0] += 0.13
            self.assertTrue(beacon.step_once())
            self.assertEqual(created[0].ticks, [1, 1, 2, 2])

            # impact=True with level=0 still triggers Level 2 danger cadence
            beacon.update_proximity(0, impact=True)
            self.assertEqual(beacon.status()['level'], 2)
            now[0] += PROX_DANGER_PERIOD_S
            self.assertTrue(beacon.step_once())
            self.assertEqual(created[0].ticks[-1], 2)

            # suppressed=True silences IMMEDIATELY
            silences_before = created[0].silence_calls
            beacon.update_proximity(2, impact=True, suppressed=True)
            self.assertEqual(beacon.status()['level'], 0)
            self.assertGreater(created[0].silence_calls, silences_before)
            now[0] += 1.0
            self.assertFalse(beacon.step_once())

            # Unsuppress -> resumes ticking immediately
            beacon.update_proximity(1, impact=False, suppressed=False)
            self.assertTrue(beacon.step_once())
            self.assertEqual(created[0].ticks[-1], 1)

            # set_enabled(False) silences IMMEDIATELY
            silences_before = created[0].silence_calls
            beacon.set_enabled(False)
            self.assertFalse(beacon.enabled)
            self.assertEqual(beacon.status()['level'], 0)
            self.assertGreater(created[0].silence_calls, silences_before)
            now[0] += 2.0
            self.assertFalse(beacon.step_once())

            # set_enabled(True) resumes if proximity is still active
            beacon.set_enabled(True)
            self.assertTrue(beacon.step_once())
            self.assertEqual(created[0].ticks[-1], 1)

            # level=0 and impact=False silences IMMEDIATELY
            silences_before = created[0].silence_calls
            beacon.update_proximity(0, impact=False)
            self.assertEqual(beacon.status()['level'], 0)
            self.assertGreater(created[0].silence_calls, silences_before)

            st = beacon.status()
            self.assertEqual(st['caution_tick_count'], 4)
            self.assertEqual(st['danger_tick_count'], 3)
            self.assertEqual(st['tick_count'], 7)
        finally:
            beacon.close()
        self.assertTrue(created[0].closed)

    def test_realtime_worker_thread_ticks_and_parks_when_cleared(self):
        fake_sy = _FakeSynthizerModule()
        fake_ctx = object()
        beacon = ProximityAudioBeacon(
            enabled=True,
            caution_period_s=0.06,
            danger_period_s=0.05,
            _synthizer_factory=lambda: (fake_sy, fake_ctx),
        )
        try:
            beacon.update_proximity(1)
            deadline = time.monotonic() + 1.0
            while beacon.status()['tick_count'] < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertGreaterEqual(beacon.status()['tick_count'], 2)

            # Clearing proximity silences immediately and parks thread (no further ticks)
            beacon.update_proximity(0)
            time.sleep(0.03)
            after_clear = beacon.status()['tick_count']
            time.sleep(0.14)
            self.assertEqual(beacon.status()['tick_count'], after_clear)
        finally:
            beacon.close()

    def test_spatial_evasion_pan_pitch_reverse_and_clear_fallback(self):
        # 1. Reverse WAV is valid and distinctly lower pitched than caution/danger ticks.
        rev_wav = pb.synth_proximity_reverse_tick()
        sr_r, pcm_r = _decode_pcm16(rev_wav)
        sr_c, pcm_c = _decode_pcm16(synth_proximity_caution_tick())
        self.assertEqual(sr_r, 44100)
        zc_r = _zero_crossings(pcm_r[:2000]) / (2000 / sr_r)
        zc_c = _zero_crossings(pcm_c[:2000]) / (2000 / sr_c)
        self.assertLess(zc_r, zc_c * 0.78)

        # 2. Compute params: right+up -> positive pan, pitch > 1; left+down -> negative pan, pitch < 1;
        #    steering straight toward escape -> centered pan (~0) & neutral pitch (~1); reverse -> centered reverse cue.
        pan_ru, pitch_ru, per_near, cue_ru = pb.compute_evasion_audio_params(
            impact_state=2, escape_local_ruf=(0.7, 0.7, 0.1), escape_direction_code='up_right', distance_m=12.0,
        )
        pan_ld, pitch_ld, per_far, cue_ld = pb.compute_evasion_audio_params(
            impact_state=1, escape_local_ruf=(-0.8, -0.6, 0.0), escape_direction_code='down_left', distance_m=85.0,
        )
        pan_ctr, pitch_ctr, _, cue_ctr = pb.compute_evasion_audio_params(
            impact_state=1, escape_local_ruf=(0.0, 0.0, 1.0), escape_direction_code='up', distance_m=40.0,
        )
        pan_rev, pitch_rev, _, cue_rev = pb.compute_evasion_audio_params(
            impact_state=2, escape_local_ruf=(0.0, 0.0, -1.0), escape_direction_code='reverse', distance_m=15.0,
        )
        self.assertEqual(cue_ru, 'evade')
        self.assertGreater(pan_ru, 0.6)
        self.assertGreater(pitch_ru, 1.15)
        self.assertEqual(cue_ld, 'evade')
        self.assertLess(pan_ld, -0.6)
        self.assertLess(pitch_ld, 0.88)
        self.assertLess(per_near, per_far)
        self.assertEqual(cue_ctr, 'evade')
        self.assertAlmostEqual(pan_ctr, 0.0, places=3)
        self.assertAlmostEqual(pitch_ctr, 1.0, places=3)
        self.assertEqual(cue_rev, 'reverse')
        self.assertEqual(pan_rev, 0.0)
        self.assertEqual(pitch_rev, 1.0)

        # 3. End-to-end Synthizer backend panning, pitch_bend, reverse buffer, and fallback to PROX L1.
        now = [50.0]
        fake_sy = _FakeSynthizerModule()
        fake_ctx = object()
        beacon = ProximityAudioBeacon(
            enabled=True,
            _synthizer_factory=lambda: (fake_sy, fake_ctx),
            _clock=lambda: now[0],
        )
        try:
            # Start with omnidirectional side PROX L1 -> centered caution tick.
            beacon.update_proximity(1)
            self.assertTrue(beacon.step_once())
            self.assertEqual(fake_sy.sources[-1].panning_scalar.value, 0.0)
            self.assertIs(fake_sy.generators[-1].buffer.value, fake_sy.buffers[0])

            # Forward obstacle appears requiring evade right+up -> overrides immediately with panned high double-tick.
            now[0] += 0.05
            live = beacon.update_obstacle_evasion(
                impact_state=2,
                escape_local_ruf=(0.8, 0.6, 0.0),
                escape_direction_code='up_right',
                distance_m=18.0,
            )
            self.assertTrue(live)
            self.assertTrue(beacon.step_once())
            self.assertGreater(fake_sy.sources[-1].panning_scalar.value, 0.7)
            self.assertGreater(fake_sy.generators[-1].pitch_bend.value, 1.15)
            self.assertIs(fake_sy.generators[-1].buffer.value, fake_sy.buffers[1])
            self.assertTrue(beacon.status()['evasion_active'])

            # Head-on reverse wall -> centered reverse buffer (buffers[2]).
            now[0] += 0.40
            beacon.update_obstacle_evasion(
                impact_state=2,
                escape_local_ruf=(0.0, 0.0, -1.0),
                escape_direction_code='reverse',
                distance_m=15.0,
            )
            self.assertTrue(beacon.step_once())
            self.assertEqual(fake_sy.sources[-1].panning_scalar.value, 0.0)
            self.assertIs(fake_sy.generators[-1].buffer.value, fake_sy.buffers[2])

            # Obstacle clears -> falls back smoothly to centered PROX L1 caution tick.
            now[0] += 0.80
            live2 = beacon.update_obstacle_evasion(impact_state=0)
            self.assertFalse(live2)
            self.assertFalse(beacon.status()['evasion_active'])
            self.assertEqual(beacon.status()['level'], 1)
            self.assertTrue(beacon.step_once())
            self.assertEqual(fake_sy.sources[-1].panning_scalar.value, 0.0)
            self.assertIs(fake_sy.generators[-1].buffer.value, fake_sy.buffers[0])

            # Side PROX also clears -> immediate silence.
            beacon.update_proximity(0)
            self.assertEqual(beacon.status()['level'], 0)
            self.assertFalse(beacon.step_once())
        finally:
            beacon.close()

    def test_update_celestial_decision_releases_lock_before_silencing_backend(self) -> None:
        silence_calls = 0

        class _RecordingBackend:
            def play_tick(self, _level: int, **_kwargs) -> None:
                pass

            def silence(self) -> None:
                nonlocal silence_calls
                silence_calls += 1

            def close(self) -> None:
                pass

        beacon = ProximityAudioBeacon(
            enabled=True,
            start_thread=False,
            backend_factory=lambda **_kwargs: _RecordingBackend(),
            _clock=lambda: 100.0,
        )
        try:
            lvl2 = SimpleNamespace(
                audio_cue_active=True,
                audio_level=2,
                audio_pan=0.5,
                audio_pitch_bend=1.1,
            )
            lvl1 = SimpleNamespace(
                audio_cue_active=True,
                audio_level=1,
                audio_pan=-0.4,
                audio_pitch_bend=1.0,
            )

            for mode, decision in (('emergency_only', lvl1), ('off', lvl2)):
                beacon.set_celestial_audio_mode('auto')
                self.assertTrue(beacon.update_celestial_decision(lvl2))
                self.assertTrue(beacon.step_once())
                self.assertEqual(beacon.status()['level'], 2)

                silence_calls = 0
                beacon.set_celestial_audio_mode(mode)
                real_silence = beacon._silence_backend_now
                entered_silence = threading.Event()
                result_box: list[bool] = []

                def _wrapped_silence() -> None:
                    entered_silence.set()
                    real_silence()

                with mock.patch.object(beacon, '_silence_backend_now', side_effect=_wrapped_silence):
                    beacon._backend_lock.acquire()
                    worker = threading.Thread(
                        target=lambda: result_box.append(beacon.update_celestial_decision(decision)),
                        daemon=True,
                    )
                    worker.start()
                    try:
                        self.assertTrue(entered_silence.wait(timeout=2.0))
                        # While holding _backend_lock, _lock must already be free (no AB-BA inversion).
                        acquired = beacon._lock.acquire(timeout=0.5)
                        self.assertTrue(acquired, f'update_celestial_decision held _lock during silence in mode={mode}')
                        beacon._lock.release()
                    finally:
                        beacon._backend_lock.release()
                    worker.join(timeout=2.0)
                    self.assertFalse(worker.is_alive())

                self.assertEqual(result_box, [False])
                self.assertFalse(beacon.status()['star_evasion_active'])
                self.assertGreaterEqual(silence_calls, 1)

            # With non-celestial proximity active and celestial mode 'off', PROX remains active.
            beacon.set_celestial_audio_mode('off')
            beacon.update_proximity(1)
            self.assertFalse(beacon.update_celestial_decision(lvl2))
            self.assertEqual(beacon.status()['level'], 1)
            self.assertFalse(beacon.status()['star_evasion_active'])

            # 'emergency_only' allows level 2 celestial decisions and blocks urgency 1 star evasion.
            beacon.set_celestial_audio_mode('emergency_only')
            self.assertTrue(beacon.update_celestial_decision(lvl2))
            self.assertTrue(beacon.status()['star_evasion_active'])
            self.assertFalse(
                beacon.update_star_evasion(
                    active=True,
                    escape_local_ruf=(0.8, 0.0, 0.0),
                    escape_direction_code='right',
                    urgency=1,
                ),
            )
            self.assertFalse(beacon.status()['star_evasion_active'])
        finally:
            beacon.close()


if __name__ == '__main__':
    unittest.main()
