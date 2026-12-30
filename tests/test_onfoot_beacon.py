"""Offline unit tests for the A-note baseline 3D HRTF OnFootChimeBeacon."""
from __future__ import annotations

import unittest

from elite_access.onfoot_beacon import (
    FRONT_ALIGN_CONE_DEG,
    LEAD_CENTER_DEADZONE_DEG,
    SEMITONE_RATIO,
    OnFootChimeBeacon,
    compute_chime_gain,
    compute_chime_interval_s,
    compute_chime_pitch_mode,
    compute_lead_guide_cue,
    compute_lead_guide_interval_s,
    compute_lead_guide_pan,
    compute_release_lead_deg,
    local_to_synthizer_pos,
    magnify_drift_azimuth_deg,
    synth_aligned_two_tone_wav,
    synth_arrival_cue_wav,
    synth_clear_chime_wav,
    synth_double_ping_wav,
    synth_release_cue_wav,
)
from native.hubs.humanoid_state.views import OnFootTarget


class _FakeChimeBackend:
    def __init__(self) -> None:
        self.chimes: list[dict] = []
        self.arrivals: int = 0
        self.releases: int = 0
        self.closed: bool = False

    def play_chime(self, *, position, gain, pitch_ratio, aligned) -> None:
        self.chimes.append({
            'position': position,
            'gain': gain,
            'pitch_ratio': pitch_ratio,
            'aligned': aligned,
        })

    def play_arrival(self) -> None:
        self.arrivals += 1

    def play_release(self) -> None:
        self.releases += 1

    def close(self) -> None:
        self.closed = True


class OnFootBeaconTests(unittest.TestCase):
    def test_a_note_hemisphere_pitch_modes(self) -> None:
        # Straight ahead within +-7.5 deg -> aligned bright 2-tone (+1 semitone)
        mode, ratio = compute_chime_pitch_mode(0.0)
        self.assertEqual(mode, 'aligned')
        self.assertAlmostEqual(ratio, SEMITONE_RATIO, places=5)
        self.assertEqual(compute_chime_pitch_mode(-7.0)[0], 'aligned')

        # Off-center outside +-7.5 deg drops out of aligned cone & smoothly boosts HRTF stereo spread
        self.assertEqual(compute_chime_pitch_mode(9.5)[0], 'front')
        self.assertGreater(magnify_drift_azimuth_deg(10.0), 14.0)
        self.assertLess(magnify_drift_azimuth_deg(-10.0), -14.0)
        self.assertGreater(magnify_drift_azimuth_deg(15.0), 20.0)
        self.assertAlmostEqual(magnify_drift_azimuth_deg(FRONT_ALIGN_CONE_DEG - 1.0), FRONT_ALIGN_CONE_DEG - 1.0, places=5)
        self.assertAlmostEqual(magnify_drift_azimuth_deg(85.0), 85.0, places=5)

        # Front hemisphere (5..75 deg) -> A# (+1 semitone)
        mode_f, ratio_f = compute_chime_pitch_mode(40.0)
        self.assertEqual(mode_f, 'front')
        self.assertAlmostEqual(ratio_f, SEMITONE_RATIO, places=5)

        # Left/Right baseline (75..105 deg) -> A (1.0)
        mode_s, ratio_s = compute_chime_pitch_mode(-90.0)
        self.assertEqual(mode_s, 'side')
        self.assertAlmostEqual(ratio_s, 1.0, places=5)

        # Rear hemisphere (>105 deg) -> G# (-1 semitone)
        mode_r, ratio_r = compute_chime_pitch_mode(150.0)
        self.assertEqual(mode_r, 'rear')
        self.assertAlmostEqual(ratio_r, 1.0 / SEMITONE_RATIO, places=5)
        self.assertEqual(compute_chime_pitch_mode(-175.0)[0], 'rear')

    def test_distance_scales_both_gain_and_cadence(self) -> None:
        self.assertGreater(compute_chime_gain(2.0), compute_chime_gain(15.0))
        self.assertGreater(compute_chime_gain(15.0), compute_chime_gain(35.0))
        self.assertLess(compute_chime_interval_s(2.0), compute_chime_interval_s(15.0))
        self.assertLess(compute_chime_interval_s(15.0), compute_chime_interval_s(35.0))

    def test_local_to_synthizer_axes_and_wav_synthesis(self) -> None:
        # Front (+Z local) -> +Y Synthizer; Right (+X local) -> +X; Up (+Y local) -> +Z
        self.assertEqual(local_to_synthizer_pos((0.0, 0.0, 1.0), radius=2.0), (0.0, 2.0, 0.0))
        self.assertEqual(local_to_synthizer_pos((1.0, 0.0, 0.0), radius=2.0), (2.0, 0.0, 0.0))
        self.assertEqual(local_to_synthizer_pos((0.0, 1.0, 0.0), radius=2.0), (0.0, 0.0, 2.0))

        for wav in (
            synth_clear_chime_wav(),
            synth_aligned_two_tone_wav(),
            synth_arrival_cue_wav(),
            synth_release_cue_wav(),
        ):
            self.assertTrue(wav.startswith(b'RIFF'))
            self.assertGreater(len(wav), 2000)

    def test_beacon_scheduler_cadence_suppression_and_retarget(self) -> None:
        now = [100.0]
        backend = _FakeChimeBackend()
        beacon = OnFootChimeBeacon(
            backend_factory=lambda: backend,
            clock=lambda: now[0],
            start_thread=False,
            beacon_mode='hrtf_3d',
        )
        tgt_front = OnFootTarget(
            target_id='vendor:1', category='vendor', kind='inter_astra', name='Ambrose',
            local_xyz=(0.0, 0.0, 4.0), distance_m=4.0, azimuth_deg=0.0,
        )
        tgt_rear = OnFootTarget(
            target_id='terminal:2', category='terminal', kind='concourse_terminal', name='Terminal',
            local_xyz=(0.0, -3.0, -18.0), distance_m=18.2, azimuth_deg=180.0,
        )

        # Disabled -> no chime
        beacon.update_target(tgt_front, suppressed=False)
        self.assertFalse(beacon.step())
        self.assertEqual(len(backend.chimes), 0)

        # Enable -> fires immediately on aligned 2-tone
        beacon.set_enabled(True)
        self.assertTrue(beacon.step())
        self.assertEqual(len(backend.chimes), 1)
        self.assertTrue(backend.chimes[0]['aligned'])

        # Before interval elapses -> silent
        now[0] += 0.1
        self.assertFalse(beacon.step())

        # Switching target resets timer immediately -> rear G# chime fires
        beacon.update_target(tgt_rear, suppressed=False)
        self.assertTrue(beacon.step())
        self.assertEqual(len(backend.chimes), 2)
        self.assertFalse(backend.chimes[1]['aligned'])
        self.assertAlmostEqual(backend.chimes[1]['pitch_ratio'], 1.0 / SEMITONE_RATIO, places=5)
        self.assertLess(backend.chimes[1]['position'][2], 0.0)  # lower floor Z < 0

        # Suppressed (menu open / unfocused) -> silent
        now[0] += 2.0
        beacon.update_target(tgt_rear, suppressed=True)
        self.assertFalse(beacon.step())
        beacon.play_arrival_cue()
        self.assertEqual(backend.arrivals, 0)

        # Unsuppressed arrival cue plays
        beacon.update_target(tgt_rear, suppressed=False)
        beacon.play_arrival_cue()
        self.assertEqual(backend.arrivals, 1)

        beacon.close()
        self.assertTrue(backend.closed)

    def test_turning_into_aligned_cone_triggers_fast_chime_without_full_wait(self) -> None:
        now = [200.0]
        backend = _FakeChimeBackend()
        beacon = OnFootChimeBeacon(
            backend_factory=lambda: backend,
            clock=lambda: now[0],
            start_thread=False,
            beacon_mode='hrtf_3d',
        )
        tgt_side = OnFootTarget(
            target_id='lift:1', category='elevator', kind='hangar_turbolift', name='1',
            local_xyz=(35.0, 0.0, 0.0), distance_m=35.0, azimuth_deg=90.0,
        )
        tgt_aligned = OnFootTarget(
            target_id='lift:1', category='elevator', kind='hangar_turbolift', name='1',
            local_xyz=(0.0, 0.0, 35.0), distance_m=35.0, azimuth_deg=2.0,
        )
        beacon.set_enabled(True)
        beacon.update_target(tgt_side, suppressed=False)
        self.assertTrue(beacon.step())
        self.assertFalse(backend.chimes[-1]['aligned'])

        # Normally at 35m interval is ~0.48s; turning dead-center must fire promptly (~0.12s)
        now[0] += 0.12
        beacon.update_target(tgt_aligned, suppressed=False, allow_release_cue=False)
        self.assertTrue(beacon.step())
        self.assertTrue(backend.chimes[-1]['aligned'])

        # Drifting out of the +-7.5 deg lock cone also triggers fast drift warning chime (~0.12s)
        tgt_drift = OnFootTarget(
            target_id='lift:1', category='elevator', kind='hangar_turbolift', name='1',
            local_xyz=(6.0, 0.0, 34.0), distance_m=35.0, azimuth_deg=12.0,
        )
        now[0] += 0.12
        beacon.update_target(tgt_drift, suppressed=False, allow_release_cue=False)
        self.assertTrue(beacon.step())
        self.assertFalse(backend.chimes[-1]['aligned'])
        # Smooth magnified HRTF stereo X (~0.53) must be noticeably stronger than raw sin(12 deg)*radius (~0.35)
        self.assertGreater(backend.chimes[-1]['position'][0], 0.48)

        # trigger_immediate() schedules next chime right away (e.g. after fine-turn tap)
        now[0] += 0.02
        self.assertFalse(beacon.step())
        beacon.trigger_immediate()
        self.assertTrue(beacon.step())
        beacon.close()

    def test_predictive_high_pitched_release_cue_fires_once_before_zero(self) -> None:
        self.assertAlmostEqual(compute_release_lead_deg(175.0), 31.5, places=2)
        self.assertEqual(compute_release_lead_deg(20.0), 8.5)
        self.assertEqual(compute_release_lead_deg(400.0), 34.0)

        now = [300.0]
        backend = _FakeChimeBackend()
        beacon = OnFootChimeBeacon(
            backend_factory=lambda: backend,
            clock=lambda: now[0],
            start_thread=False,
            beacon_mode='hrtf_3d',
        )
        beacon.set_enabled(True)

        def _tgt(az: float) -> OnFootTarget:
            return OnFootTarget(
                target_id='ship:own', category='ship', kind='ship_boarding', name='Ship',
                local_xyz=(0.0, 0.0, 20.0), distance_m=20.0, azimuth_deg=az,
            )

        # Sweep rapidly at ~175 deg/s (7 deg per 40ms tick) from +60 deg toward 0 deg
        beacon.update_target(_tgt(60.0), suppressed=False)
        self.assertEqual(backend.releases, 0)
        for az in (53.0, 46.0, 39.0, 32.0):
            now[0] += 0.04
            beacon.update_target(_tgt(az), suppressed=False)
            self.assertEqual(backend.releases, 0)

        # Crossing below predictive lead (~28 deg at 175 deg/s) fires high-pitched release ping ONCE
        now[0] += 0.04
        beacon.update_target(_tgt(25.0), suppressed=False)
        self.assertEqual(backend.releases, 1)

        # Continuing through center (18 -> 11 -> 4 -> -3) must NEVER double-ping!
        for az in (18.0, 11.0, 4.0, -3.0):
            now[0] += 0.04
            beacon.update_target(_tgt(az), suppressed=False)
        self.assertEqual(backend.releases, 1)

        # Turning AWAY from target (-15 -> -30 -> -45) must NOT fire release ping
        for az in (-15.0, -30.0, -45.0):
            now[0] += 0.04
            beacon.update_target(_tgt(az), suppressed=False)
        self.assertEqual(backend.releases, 1)

        # Sweeping back from -45 deg after cooldown (>0.45s) while pose_fresh=False does NOT fire,
        # and allow_release_cue=False (e.g. magnetic align pulsing) suppresses it too.
        now[0] += 0.50
        beacon.update_target(_tgt(-45.0), suppressed=False, pose_fresh=True)
        now[0] += 0.04
        beacon.update_target(_tgt(-20.0), suppressed=False, pose_fresh=False)
        self.assertEqual(backend.releases, 1)
        now[0] += 0.04
        beacon.update_target(_tgt(-38.0), suppressed=False, pose_fresh=True)
        now[0] += 0.04
        beacon.update_target(_tgt(-20.0), suppressed=False, pose_fresh=True, allow_release_cue=False)
        self.assertEqual(backend.releases, 1)

        # Fresh human sweep back from -40 deg -> -24 deg re-arms & fires cleanly once!
        now[0] += 0.50
        beacon.update_target(_tgt(-40.0), suppressed=False, pose_fresh=True)
        now[0] += 0.04
        beacon.update_target(_tgt(-33.0), suppressed=False, pose_fresh=True)
        self.assertEqual(backend.releases, 1)
        now[0] += 0.04
        beacon.update_target(_tgt(-26.0), suppressed=False, pose_fresh=True)
        self.assertEqual(backend.releases, 2)

        # Damped PWM turning (~50 deg/s with 0-deg flat gaps between 24ms pulses) still triggers cleanly ~9 deg before 0!
        now[0] += 0.55
        beacon.update_target(_tgt(30.0), suppressed=False, pose_fresh=True)
        for az in (25.5, 25.5, 21.0, 21.0, 16.5, 16.5, 12.0, 12.0, 7.5):
            now[0] += 0.04
            beacon.update_target(_tgt(az), suppressed=False, pose_fresh=True)
        self.assertEqual(backend.releases, 3)
        beacon.close()

    def test_directional_chime_is_monophonic_never_overlapping_two_directions(self) -> None:
        from elite_access.onfoot_beacon import SynthizerChimeBackend

        class _Prop:
            def __init__(self) -> None:
                self.value = None

        live_sources: list[object] = []

        class _FakeSrc:
            def __init__(self, _ctx, _strat) -> None:
                self.position = _Prop()
                self.gain = _Prop()
                self.removed = False
                self.freed = False
                live_sources.append(self)

            def add_generator(self, _g) -> None:
                pass

            def remove_generator(self, _g) -> None:
                self.removed = True

            def dec_ref(self) -> None:
                self.freed = True

        class _FakeGen:
            def __init__(self, _ctx) -> None:
                self.buffer = _Prop()
                self.looping = _Prop()
                self.pitch_bend = _Prop()
                self.freed = False

            def dec_ref(self) -> None:
                self.freed = True

        class _FakeSy:
            class PannerStrategy:
                HRTF = 1
                STEREO = 2

            Source3D = _FakeSrc
            ScalarPannedSource = _FakeSrc
            BufferGenerator = _FakeGen

        backend = object.__new__(SynthizerChimeBackend)
        import threading
        backend._sy = _FakeSy
        backend._ctx = object()
        backend._voice_lock = threading.Lock()
        backend._closed = False
        backend._active = []
        backend._directional_voice = None
        backend._chime_buf = object()
        backend._aligned_buf = object()
        backend._arrival_buf = object()
        backend._waypoint_buf = object()
        backend._release_buf = object()
        backend._double_buf = object()

        # Fire left chime, then immediately fire right chime -> left chime MUST be stopped & disposed!
        backend.play_chime(position=(-1.5, 0.5, 0.0), gain=0.5, pitch_ratio=1.0, aligned=False)
        first = live_sources[-1]
        self.assertFalse(first.removed)
        backend.play_chime(position=(1.5, 0.5, 0.0), gain=0.5, pitch_ratio=1.0, aligned=False)
        second = live_sources[-1]
        self.assertTrue(first.removed)
        self.assertTrue(first.freed)
        self.assertFalse(second.removed)

        # Lead-guide stereo double-ping also replaces active directional voice monophonically
        for src_cls in (_FakeSrc,):
            src_cls.panning_scalar = _Prop()
        backend.play_lead_guide(pan=-1.0, gain=0.6, pitch_ratio=1.0 / SEMITONE_RATIO, double_ping=True, mode='pivot')
        third = live_sources[-1]
        self.assertTrue(second.removed)
        self.assertTrue(second.freed)

        # Release ping stops any active directional chime so two cues never collide
        backend.play_release()
        self.assertTrue(third.removed)
        self.assertTrue(third.freed)

    def test_lead_guide_1d_stereo_states_hysteresis_and_double_ping_wav(self) -> None:
        wav = synth_double_ping_wav()
        self.assertTrue(wav.startswith(b'RIFF'))
        self.assertGreater(len(wav), 2000)

        # 1. Center (|az| <= 6.5 deg, clear ahead) -> A5 (1.0), pure center pan (0.0), single ping
        mode, ratio, pan, dbl = compute_lead_guide_cue(0.0)
        self.assertEqual((mode, pan, dbl), ('center', 0.0, False))
        self.assertAlmostEqual(ratio, 1.0, places=5)
        self.assertEqual(compute_lead_guide_pan(LEAD_CENTER_DEADZONE_DEG - 0.5), 0.0)

        # 2. Gentle steer (10 deg / -25 deg) -> G#5 (-1 semitone), unmistakable L/R pan, single ping
        mode_s, ratio_s, pan_s, dbl_s = compute_lead_guide_cue(10.0)
        self.assertEqual((mode_s, dbl_s), ('steer', False))
        self.assertAlmostEqual(ratio_s, 1.0 / SEMITONE_RATIO, places=5)
        self.assertGreater(pan_s, 0.38)
        self.assertLess(compute_lead_guide_pan(-25.0), -0.68)

        # 3. Sharp turn (>45 deg or behind 160 deg) -> warm G5..G#5 rising toward 45 deg, hard L/R pan (+-1.0), double ping
        mode_p, ratio_p, pan_p, dbl_p = compute_lead_guide_cue(-155.0)
        self.assertEqual((mode_p, pan_p, dbl_p), ('pivot', -1.0, True))
        _, ratio_mid, _, _ = compute_lead_guide_cue(-90.0)
        _, ratio_near, _, _ = compute_lead_guide_cue(-46.0)
        self.assertLess(ratio_p, ratio_mid)
        self.assertLess(ratio_mid, ratio_near)
        self.assertLessEqual(ratio_near, 1.0 / SEMITONE_RATIO + 1e-5)
        self.assertGreaterEqual(ratio_p, 1.0 / (SEMITONE_RATIO ** 2) - 1e-5)

        # 4. Forward wall blocked even while aimed at 2 deg -> pivot double-ping toward open side!
        mode_b, ratio_b, pan_b, dbl_b = compute_lead_guide_cue(2.0, forward_blocked=True, preferred_turn_sign=1)
        self.assertEqual((mode_b, pan_b, dbl_b), ('pivot', 1.0, True))
        self.assertAlmostEqual(ratio_b, 1.0 / SEMITONE_RATIO, places=5)

        # 5. Live scheduler test: sticky pivot sign near +-180 deg never flip-flops Left <-> Right
        class _LeadBackend:
            def __init__(self) -> None:
                self.cues: list[dict] = []

            def play_lead_guide(self, *, pan, gain, pitch_ratio, double_ping, mode) -> None:
                self.cues.append({
                    'pan': pan, 'gain': gain, 'pitch_ratio': pitch_ratio,
                    'double_ping': double_ping, 'mode': mode,
                })

            def close(self) -> None:
                pass

        now = [500.0]
        lb = _LeadBackend()
        beacon = OnFootChimeBeacon(backend_factory=lambda: lb, clock=lambda: now[0], start_thread=False)
        beacon.set_enabled(True)

        def _t(az: float) -> OnFootTarget:
            return OnFootTarget(
                target_id='ship:own', category='ship', kind='ship_boarding', name='Ship',
                local_xyz=(0.0, 0.0, 15.0), distance_m=15.0, azimuth_deg=az,
            )

        beacon.update_target(_t(175.0), suppressed=False, preferred_turn_sign=1)
        self.assertTrue(beacon.step())
        self.assertEqual((lb.cues[-1]['mode'], lb.cues[-1]['pan'], lb.cues[-1]['double_ping']), ('pivot', 1.0, True))

        # Tiny drift across +-180 boundary to -176 deg MUST stay hard RIGHT (+1.0), never flip to -1.0!
        now[0] += 0.60
        beacon.update_target(_t(-176.0), suppressed=False, preferred_turn_sign=-1)
        self.assertTrue(beacon.step())
        self.assertEqual((lb.cues[-1]['mode'], lb.cues[-1]['pan'], lb.cues[-1]['double_ping']), ('pivot', 1.0, True))

        # Turning into center (2 deg) fires single A5 center ping promptly!
        now[0] += 0.15
        beacon.update_target(_t(2.0), suppressed=False, allow_release_cue=False)
        self.assertTrue(beacon.step())
        self.assertEqual((lb.cues[-1]['mode'], lb.cues[-1]['pan'], lb.cues[-1]['double_ping']), ('center', 0.0, False))
        self.assertAlmostEqual(lb.cues[-1]['pitch_ratio'], 1.0, places=5)

        # 6. Close-range cadence poise: off-center 'steer' (>= 0.36s) & 'pivot' (>= 0.50s) never rush frantically,
        #    while easing smoothly as the player turns from 170 deg -> 50 deg!
        self.assertLess(compute_lead_guide_interval_s(2.0, 'center'), compute_lead_guide_interval_s(2.0, 'steer'))
        self.assertGreaterEqual(compute_lead_guide_interval_s(2.0, 'steer'), 0.36)
        self.assertGreaterEqual(compute_lead_guide_interval_s(2.0, 'pivot'), 0.50)
        self.assertGreater(
            compute_lead_guide_interval_s(2.0, 'pivot', az_deg=170.0),
            compute_lead_guide_interval_s(2.0, 'pivot', az_deg=50.0),
        )

        # 7. Sync updates passing forward_blocked=None / preferred_turn_sign=None MUST preserve probed state!
        now[0] += 0.60
        beacon.update_target(_t(1.0), suppressed=False, forward_blocked=True, preferred_turn_sign=-1)
        beacon.update_target(_t(1.0), suppressed=False, pose_fresh=False, forward_blocked=None, preferred_turn_sign=None)
        self.assertTrue(beacon.step())
        self.assertEqual((lb.cues[-1]['mode'], lb.cues[-1]['pan'], lb.cues[-1]['double_ping']), ('pivot', -1.0, True))

        # Reset forward_blocked back to False before close-range pivot non-chopping test
        beacon.update_target(_t(1.0), suppressed=False, forward_blocked=False, preferred_turn_sign=0)

        # At 2m close range in pivot double-ping mode, sweeping 20 deg after only 0.20s MUST NOT chop/retrigger!
        def _close(az: float) -> OnFootTarget:
            return OnFootTarget(
                target_id='ship:own', category='ship', kind='ship_boarding', name='Ship',
                local_xyz=(0.0, 0.0, 2.0), distance_m=2.0, azimuth_deg=az,
            )

        now[0] += 0.50
        beacon.update_target(_close(85.0), suppressed=False, allow_release_cue=False)
        self.assertTrue(beacon.step())
        cnt_before = len(lb.cues)
        now[0] += 0.20
        beacon.update_target(_close(65.0), suppressed=False, allow_release_cue=False)
        self.assertFalse(beacon.step())
        self.assertEqual(len(lb.cues), cnt_before)

        # 8. Close-range 16 deg -> 6 deg correction arms & fires predictive A6 release ping!
        class _RelBackend(_LeadBackend):
            def __init__(self) -> None:
                super().__init__()
                self.releases = 0

            def play_release(self) -> None:
                self.releases += 1

        rb = _RelBackend()
        b2 = OnFootChimeBeacon(backend_factory=lambda: rb, clock=lambda: now[0], start_thread=False)
        b2.set_enabled(True)
        b2.update_target(_close(16.0), suppressed=False, pose_fresh=True)
        for az in (14.0, 12.0, 10.0, 8.0, 6.0):
            now[0] += 0.04
            b2.update_target(_close(az), suppressed=False, pose_fresh=True)
        self.assertEqual(rb.releases, 1)
        b2.close()
        beacon.close()


if __name__ == '__main__':
    unittest.main()
