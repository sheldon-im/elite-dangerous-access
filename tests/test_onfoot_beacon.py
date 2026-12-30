"""Offline unit tests for the A-note baseline 3D HRTF / Request #67 OnFootChimeBeacon."""
from __future__ import annotations

import io
import math
import unittest
import wave

from elite_access.onfoot_beacon import (
    BASE_A_HZ,
    BELL_ATTACK_S,
    BELL_HARMONICS,
    BELL_PEAK_TARGET,
    DOUBLE_PING_TOTAL_S,
    FRONT_ALIGN_CONE_DEG,
    LEAD_CENTER_DEADZONE_DEG,
    LEAD_CENTER_MIN_INTERVAL_S,
    LEAD_PIVOT_MIN_INTERVAL_S,
    LEAD_PIVOT_RETRIGGER_GAP_S,
    LEAD_STEER_MIN_INTERVAL_S,
    LEAD_STEER_RETRIGGER_GAP_S,
    SEMITONE_RATIO,
    SINGLE_PING_DURATION_S,
    ForwardBlockSchmitt,
    OnFootChimeBeacon,
    classify_lead_guide_mode,
    compute_center_deadzone_deg,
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


def _wav_duration_s(wav_bytes: bytes) -> float:
    with wave.open(io.BytesIO(wav_bytes), 'rb') as wf:
        return wf.getnframes() / float(wf.getframerate())


class OnFootBeaconTests(unittest.TestCase):
    def test_a_note_hemisphere_pitch_modes(self) -> None:
        mode, ratio = compute_chime_pitch_mode(0.0)
        self.assertEqual(mode, 'aligned')
        self.assertAlmostEqual(ratio, SEMITONE_RATIO, places=5)
        self.assertEqual(compute_chime_pitch_mode(-7.0)[0], 'aligned')

        self.assertEqual(compute_chime_pitch_mode(9.5)[0], 'front')
        self.assertGreater(magnify_drift_azimuth_deg(10.0), 14.0)
        self.assertLess(magnify_drift_azimuth_deg(-10.0), -14.0)
        self.assertGreater(magnify_drift_azimuth_deg(15.0), 20.0)
        self.assertAlmostEqual(magnify_drift_azimuth_deg(FRONT_ALIGN_CONE_DEG - 1.0), FRONT_ALIGN_CONE_DEG - 1.0, places=5)
        self.assertAlmostEqual(magnify_drift_azimuth_deg(85.0), 85.0, places=5)

        mode_f, ratio_f = compute_chime_pitch_mode(40.0)
        self.assertEqual(mode_f, 'front')
        self.assertAlmostEqual(ratio_f, SEMITONE_RATIO, places=5)

        mode_s, ratio_s = compute_chime_pitch_mode(-90.0)
        self.assertEqual(mode_s, 'side')
        self.assertAlmostEqual(ratio_s, 1.0, places=5)

        mode_r, ratio_r = compute_chime_pitch_mode(150.0)
        self.assertEqual(mode_r, 'rear')
        self.assertAlmostEqual(ratio_r, 1.0 / SEMITONE_RATIO, places=5)
        self.assertEqual(compute_chime_pitch_mode(-175.0)[0], 'rear')

    def test_distance_scales_both_gain_and_cadence(self) -> None:
        self.assertGreater(compute_chime_gain(2.0), compute_chime_gain(15.0))
        self.assertGreater(compute_chime_gain(15.0), compute_chime_gain(35.0))
        self.assertLess(compute_chime_interval_s(2.0), compute_chime_interval_s(15.0))
        self.assertLess(compute_chime_interval_s(15.0), compute_chime_interval_s(35.0))

    def test_local_to_synthizer_axes_and_request67_wav_synthesis(self) -> None:
        self.assertEqual(local_to_synthizer_pos((0.0, 0.0, 1.0), radius=2.0), (0.0, 2.0, 0.0))
        self.assertEqual(local_to_synthizer_pos((1.0, 0.0, 0.0), radius=2.0), (2.0, 0.0, 0.0))
        self.assertEqual(local_to_synthizer_pos((0.0, 1.0, 0.0), radius=2.0), (0.0, 0.0, 2.0))

        single_wav = synth_clear_chime_wav(BASE_A_HZ)
        double_wav = synth_double_ping_wav(BASE_A_HZ)
        for wav in (
            single_wav,
            double_wav,
            synth_aligned_two_tone_wav(),
            synth_arrival_cue_wav(),
            synth_release_cue_wav(),
        ):
            self.assertTrue(wav.startswith(b'RIFF'))
            self.assertGreater(len(wav), 2000)

        # Request #67 exact WAV durations, identical harmonics, & non-clipping retrigger margin
        self.assertAlmostEqual(_wav_duration_s(single_wav), SINGLE_PING_DURATION_S, delta=0.002)
        self.assertAlmostEqual(_wav_duration_s(double_wav), DOUBLE_PING_TOTAL_S, delta=0.002)
        self.assertAlmostEqual(SINGLE_PING_DURATION_S * SEMITONE_RATIO, 0.217, delta=0.002)
        self.assertAlmostEqual(DOUBLE_PING_TOTAL_S * SEMITONE_RATIO, 0.281, delta=0.002)
        self.assertGreaterEqual(LEAD_STEER_RETRIGGER_GAP_S, 0.26)
        self.assertGreaterEqual(LEAD_PIVOT_RETRIGGER_GAP_S, 0.34)
        self.assertLess(SINGLE_PING_DURATION_S * SEMITONE_RATIO, LEAD_STEER_RETRIGGER_GAP_S)
        self.assertLess(DOUBLE_PING_TOTAL_S * SEMITONE_RATIO, LEAD_PIVOT_RETRIGGER_GAP_S)
        self.assertEqual(BELL_HARMONICS, ((1.0, 0.79, 0.0), (0.5, 0.14, 7.0), (2.0, 0.15, 16.0), (3.0, 0.045, 24.0)))
        self.assertAlmostEqual(BELL_ATTACK_S, 0.008, places=6)
        self.assertAlmostEqual(BELL_PEAK_TARGET, 0.70, places=6)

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

        beacon.update_target(tgt_front, suppressed=False)
        self.assertFalse(beacon.step())
        self.assertEqual(len(backend.chimes), 0)

        beacon.set_enabled(True)
        self.assertTrue(beacon.step())
        self.assertEqual(len(backend.chimes), 1)
        self.assertTrue(backend.chimes[0]['aligned'])

        now[0] += 0.1
        self.assertFalse(beacon.step())

        beacon.update_target(tgt_rear, suppressed=False)
        self.assertTrue(beacon.step())
        self.assertEqual(len(backend.chimes), 2)
        self.assertFalse(backend.chimes[1]['aligned'])
        self.assertAlmostEqual(backend.chimes[1]['pitch_ratio'], 1.0 / SEMITONE_RATIO, places=5)
        self.assertLess(backend.chimes[1]['position'][2], 0.0)

        now[0] += 2.0
        beacon.update_target(tgt_rear, suppressed=True)
        self.assertFalse(beacon.step())
        beacon.play_arrival_cue()
        self.assertEqual(backend.arrivals, 0)

        # Dual-channel: directional_muted silences chimes while arrival cue plays cleanly!
        beacon.update_target(tgt_rear, hard_suppressed=False, directional_muted=True)
        self.assertFalse(beacon.step())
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

        now[0] += 0.12
        beacon.update_target(tgt_aligned, suppressed=False, allow_release_cue=False)
        self.assertTrue(beacon.step())
        self.assertTrue(backend.chimes[-1]['aligned'])

        tgt_drift = OnFootTarget(
            target_id='lift:1', category='elevator', kind='hangar_turbolift', name='1',
            local_xyz=(6.0, 0.0, 34.0), distance_m=35.0, azimuth_deg=12.0,
        )
        now[0] += 0.12
        beacon.update_target(tgt_drift, suppressed=False, allow_release_cue=False)
        self.assertTrue(beacon.step())
        self.assertFalse(backend.chimes[-1]['aligned'])
        self.assertGreater(backend.chimes[-1]['position'][0], 0.48)

        now[0] += 0.02
        self.assertFalse(beacon.step())
        beacon.trigger_immediate()
        self.assertTrue(beacon.step())
        beacon.close()

    def test_predictive_a6_release_cue_requires_measured_camera_yaw_or_manual_turn(self) -> None:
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

        # 0. Target azimuth shrinks rapidly due to lateral walk/waypoint shift while camera yaw stays STILL (0 deg/s)
        #    and no manual turn key is held -> A6 release ping MUST NOT misfire!
        beacon.update_target(_tgt(50.0), suppressed=False, camera_yaw_deg=100.0, manual_turn_active=False)
        for az in (40.0, 30.0, 20.0, 10.0, 3.0):
            now[0] += 0.04
            beacon.update_target(_tgt(az), suppressed=False, camera_yaw_deg=100.0, manual_turn_active=False)
        self.assertEqual(backend.releases, 0)

        # Also when camera_yaw_deg is omitted and manual_turn_active=False -> NEVER fires solely on target azimuth rate!
        now[0] += 0.50
        beacon.update_target(_tgt(50.0), suppressed=False)
        for az in (40.0, 30.0, 20.0, 10.0, 3.0):
            now[0] += 0.04
            beacon.update_target(_tgt(az), suppressed=False)
        self.assertEqual(backend.releases, 0)

        # 1. Sweep camera right at ~175 deg/s (7 deg per 40ms tick): yaw increases 100 -> 135 as az decreases 60 -> 25
        now[0] += 0.50
        yaw = 100.0
        beacon.update_target(_tgt(60.0), suppressed=False, camera_yaw_deg=yaw)
        self.assertEqual(backend.releases, 0)
        for az in (53.0, 46.0, 39.0, 32.0):
            now[0] += 0.04
            yaw += 7.0
            beacon.update_target(_tgt(az), suppressed=False, camera_yaw_deg=yaw)
            self.assertEqual(backend.releases, 0)

        # Crossing below predictive lead (~31.5 deg at 175 deg/s) fires A6 release ping ONCE
        now[0] += 0.04
        yaw += 7.0
        beacon.update_target(_tgt(25.0), suppressed=False, camera_yaw_deg=yaw)
        self.assertEqual(backend.releases, 1)

        # Continuing through center (18 -> 11 -> 4 -> -3) must NEVER double-ping!
        for az in (18.0, 11.0, 4.0, -3.0):
            now[0] += 0.04
            yaw += 7.0
            beacon.update_target(_tgt(az), suppressed=False, camera_yaw_deg=yaw)
        self.assertEqual(backend.releases, 1)

        # Turning AWAY from target (-15 -> -30 -> -45) must NOT fire release ping
        for az in (-15.0, -30.0, -45.0):
            now[0] += 0.04
            yaw += 15.0
            beacon.update_target(_tgt(az), suppressed=False, camera_yaw_deg=yaw)
        self.assertEqual(backend.releases, 1)

        # pose_fresh=False or allow_release_cue=False suppresses A6 ping
        now[0] += 0.50
        beacon.update_target(_tgt(-45.0), suppressed=False, pose_fresh=True, camera_yaw_deg=yaw)
        now[0] += 0.04
        beacon.update_target(_tgt(-20.0), suppressed=False, pose_fresh=False, camera_yaw_deg=yaw - 25.0)
        self.assertEqual(backend.releases, 1)
        now[0] += 0.04
        beacon.update_target(_tgt(-38.0), suppressed=False, pose_fresh=True, camera_yaw_deg=yaw)
        now[0] += 0.04
        beacon.update_target(_tgt(-20.0), suppressed=False, pose_fresh=True, allow_release_cue=False, camera_yaw_deg=yaw - 18.0)
        self.assertEqual(backend.releases, 1)

        # Fresh human sweep back from -40 deg -> -26 deg (camera turning left) fires cleanly once!
        now[0] += 0.50
        yaw = 200.0
        beacon.update_target(_tgt(-40.0), suppressed=False, pose_fresh=True, camera_yaw_deg=yaw)
        now[0] += 0.04
        beacon.update_target(_tgt(-33.0), suppressed=False, pose_fresh=True, camera_yaw_deg=yaw - 7.0)
        self.assertEqual(backend.releases, 1)
        now[0] += 0.04
        beacon.update_target(_tgt(-26.0), suppressed=False, pose_fresh=True, camera_yaw_deg=yaw - 14.0)
        self.assertEqual(backend.releases, 2)

        # Active manual turn input with >= 20 deg/s closing also passes gate cleanly!
        now[0] += 0.55
        beacon.update_target(_tgt(30.0), suppressed=False, pose_fresh=True, manual_turn_active=True)
        for az in (25.5, 25.5, 21.0, 21.0, 16.5, 16.5, 12.0, 12.0, 7.5):
            now[0] += 0.04
            beacon.update_target(_tgt(az), suppressed=False, pose_fresh=True, manual_turn_active=True)
        self.assertEqual(backend.releases, 3)
        beacon.close()

    def test_directional_chime_is_monophonic_never_overlapping_two_directions(self) -> None:
        from elite_access.onfoot_beacon import SynthizerChimeBackend
        import threading

        class _Prop:
            def __init__(self) -> None:
                self.value = None

        live_sources: list[object] = []

        class _FakeSrc:
            panning_scalar = _Prop()

            def __init__(self, _ctx, _strat) -> None:
                self.position = _Prop()
                self.gain = _Prop()
                self.panning_scalar = _Prop()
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

        backend.play_chime(position=(-1.5, 0.5, 0.0), gain=0.5, pitch_ratio=1.0, aligned=False)
        first = live_sources[-1]
        self.assertFalse(first.removed)
        backend.play_chime(position=(1.5, 0.5, 0.0), gain=0.5, pitch_ratio=1.0, aligned=False)
        second = live_sources[-1]
        self.assertTrue(first.removed)
        self.assertTrue(first.freed)
        self.assertFalse(second.removed)

        backend.play_lead_guide(pan=-1.0, gain=0.6, pitch_ratio=1.0 / SEMITONE_RATIO, double_ping=True, mode='pivot')
        third = live_sources[-1]
        self.assertTrue(second.removed)
        self.assertTrue(second.freed)

        backend.play_release()
        self.assertTrue(third.removed)
        self.assertTrue(third.freed)

    def test_lead_guide_request67_pitches_three_boundary_schmitt_and_cadence_floors(self) -> None:
        # 1. Default Request #67: center=A5 (1.0), steer=G#5 (1/SEMITONE), pivot=G#5 (extra_semi=False!)
        mode_c, ratio_c, pan_c, dbl_c = compute_lead_guide_cue(0.0)
        self.assertEqual((mode_c, pan_c, dbl_c), ('center', 0.0, False))
        self.assertAlmostEqual(ratio_c, 1.0, places=5)
        self.assertEqual(compute_lead_guide_pan(LEAD_CENTER_DEADZONE_DEG - 0.5), 0.0)

        mode_s, ratio_s, pan_s, dbl_s = compute_lead_guide_cue(10.0)
        self.assertEqual((mode_s, dbl_s), ('steer', False))
        self.assertAlmostEqual(ratio_s, 1.0 / SEMITONE_RATIO, places=5)
        self.assertGreater(pan_s, 0.38)
        self.assertLess(compute_lead_guide_pan(-25.0), -0.68)

        # Pivot stays constant G#5 by default across -46, -90, -155 deg (no extra G5 drop)
        mode_p, ratio_p, pan_p, dbl_p = compute_lead_guide_cue(-155.0)
        self.assertEqual((mode_p, pan_p, dbl_p), ('pivot', -1.0, True))
        _, ratio_mid, _, _ = compute_lead_guide_cue(-90.0)
        _, ratio_near, _, _ = compute_lead_guide_cue(-46.0)
        self.assertAlmostEqual(ratio_p, 1.0 / SEMITONE_RATIO, places=5)
        self.assertAlmostEqual(ratio_mid, 1.0 / SEMITONE_RATIO, places=5)
        self.assertAlmostEqual(ratio_near, 1.0 / SEMITONE_RATIO, places=5)

        # Opt-in 3-pitch profile (A#5 / A5 / G#5) works ONLY when explicitly chosen
        self.assertAlmostEqual(compute_lead_guide_cue(0.0, pitch_profile='three_pitch')[1], SEMITONE_RATIO, places=5)
        self.assertAlmostEqual(compute_lead_guide_cue(20.0, pitch_profile='three_pitch')[1], 1.0, places=5)
        self.assertAlmostEqual(compute_lead_guide_cue(90.0, pitch_profile='three_pitch')[1], 1.0 / SEMITONE_RATIO, places=5)

        # 2. 3-boundary Schmitt-Trigger: center<->steer (6.5/8.5 + close constant-width <=2.5m), steer<->pivot
        self.assertEqual(classify_lead_guide_mode(7.5, prev_mode='center'), 'center')
        self.assertEqual(classify_lead_guide_mode(8.6, prev_mode='center'), 'steer')
        self.assertEqual(classify_lead_guide_mode(7.5, prev_mode='steer'), 'steer')
        self.assertEqual(classify_lead_guide_mode(6.4, prev_mode='steer'), 'center')
        # Inside 2.5m (e.g. d=1.0m -> arcsin(0.25)=14.48 deg), constant-width center deadband widens smoothly
        cw_enter, cw_exit = compute_center_deadzone_deg(1.0)
        self.assertAlmostEqual(cw_enter, math.degrees(math.asin(0.25)), places=3)
        self.assertAlmostEqual(cw_exit, cw_enter + 2.0, places=3)
        self.assertEqual(classify_lead_guide_mode(13.0, distance_m=1.0, prev_mode='steer'), 'center')
        # steer<->pivot hysteresis: default 45/38, Tier 1 38/32
        self.assertEqual(classify_lead_guide_mode(40.0, prev_mode='pivot', tier1_steering=False), 'pivot')
        self.assertEqual(classify_lead_guide_mode(37.5, prev_mode='pivot', tier1_steering=False), 'steer')
        self.assertEqual(classify_lead_guide_mode(39.0, prev_mode='steer', tier1_steering=True), 'pivot')
        self.assertEqual(classify_lead_guide_mode(35.0, prev_mode='pivot', tier1_steering=True), 'pivot')
        self.assertEqual(classify_lead_guide_mode(31.5, prev_mode='pivot', tier1_steering=True), 'steer')

        # Boundary 3: forward_blocked 1.25/1.60 Schmitt + PropNPC never exempted in final LOS approach
        fbs = ForwardBlockSchmitt()
        self.assertFalse(fbs.update(1.40))
        self.assertTrue(fbs.update(1.20))
        self.assertTrue(fbs.update(1.50))  # < 1.60 stays blocked
        self.assertFalse(fbs.update(1.62))
        # Final LOS approach exempts static wall, NEVER dynamic PropNPC!
        self.assertFalse(fbs.update(0.80, dynamic_fwd_m=None, final_los_approach=True))
        self.assertTrue(fbs.update(2.50, dynamic_fwd_m=1.10, final_los_approach=True))

        # 3. Forward wall blocked NEVER inverts front/side pan sign opposite geometric azimuth!
        mode_b, ratio_b, pan_b, dbl_b = compute_lead_guide_cue(28.0, forward_blocked=True, preferred_turn_sign=-1)
        self.assertEqual((mode_b, pan_b, dbl_b), ('pivot', 1.0, True))
        self.assertAlmostEqual(ratio_b, 1.0 / SEMITONE_RATIO, places=5)
        # Bug #7: 2.2-2.5 m off-center steer uses c_enter so pan is NEVER 0.000
        mode_cw, _r_cw, pan_cw, _d_cw = compute_lead_guide_cue(5.94, distance_m=2.5)
        self.assertEqual(mode_cw, 'steer')
        self.assertGreater(pan_cw, 0.30)

        # 4. Live scheduler tests: rear sticky pivot sign & cadence floors (0.28 / 0.38 / 0.50 s)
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
        beacon = OnFootChimeBeacon(backend_factory=lambda: lb, clock=lambda: now[0], start_thread=False, beacon_mode='lead_guide')
        beacon.set_enabled(True)

        def _t(az: float) -> OnFootTarget:
            return OnFootTarget(
                target_id='ship:own', category='ship', kind='ship_boarding', name='Ship',
                local_xyz=(0.0, 0.0, 15.0), distance_m=15.0, azimuth_deg=az,
            )

        beacon.update_target(_t(175.0), suppressed=False, preferred_turn_sign=1)
        self.assertTrue(beacon.step())
        self.assertEqual((lb.cues[-1]['mode'], lb.cues[-1]['pan'], lb.cues[-1]['double_ping']), ('pivot', 1.0, True))

        now[0] += 0.60
        beacon.update_target(_t(-176.0), suppressed=False, preferred_turn_sign=-1)
        self.assertTrue(beacon.step())
        self.assertEqual((lb.cues[-1]['mode'], lb.cues[-1]['pan'], lb.cues[-1]['double_ping']), ('pivot', 1.0, True))

        now[0] += 0.15
        beacon.update_target(_t(2.0), suppressed=False, allow_release_cue=False)
        self.assertTrue(beacon.step())
        self.assertEqual((lb.cues[-1]['mode'], lb.cues[-1]['pan'], lb.cues[-1]['double_ping']), ('center', 0.0, False))
        self.assertAlmostEqual(lb.cues[-1]['pitch_ratio'], 1.0, places=5)

        self.assertGreaterEqual(compute_lead_guide_interval_s(1.5, 'center'), LEAD_CENTER_MIN_INTERVAL_S)
        self.assertGreaterEqual(compute_lead_guide_interval_s(1.5, 'steer'), LEAD_STEER_MIN_INTERVAL_S)
        self.assertGreaterEqual(compute_lead_guide_interval_s(1.5, 'pivot'), LEAD_PIVOT_MIN_INTERVAL_S)
        self.assertGreater(
            compute_lead_guide_interval_s(2.0, 'pivot', az_deg=170.0),
            compute_lead_guide_interval_s(2.0, 'pivot', az_deg=50.0),
        )

        # Sync updates passing forward_blocked=None / preferred_turn_sign=None preserve probed state (pan stays geometrically faithful)
        now[0] += 0.60
        beacon.update_target(_t(1.0), suppressed=False, forward_blocked=True, preferred_turn_sign=-1)
        beacon.update_target(_t(1.0), suppressed=False, pose_fresh=False, forward_blocked=None, preferred_turn_sign=None)
        self.assertTrue(beacon.step())
        self.assertEqual((lb.cues[-1]['mode'], lb.cues[-1]['pan'], lb.cues[-1]['double_ping']), ('pivot', 0.0, True))
        beacon.update_target(_t(1.0), suppressed=False, forward_blocked=False, preferred_turn_sign=0)

        # Close-range pivot non-chopping: sweeping after 0.25s (< 0.34s gap) MUST NOT truncate/retrigger!
        def _close(az: float) -> OnFootTarget:
            return OnFootTarget(
                target_id='ship:own', category='ship', kind='ship_boarding', name='Ship',
                local_xyz=(0.0, 0.0, 2.0), distance_m=2.0, azimuth_deg=az,
            )

        now[0] += 0.55
        beacon.update_target(_close(85.0), suppressed=False, allow_release_cue=False)
        self.assertTrue(beacon.step())
        cnt_before = len(lb.cues)
        now[0] += 0.25
        beacon.update_target(_close(65.0), suppressed=False, allow_release_cue=False)
        self.assertFalse(beacon.step())
        self.assertEqual(len(lb.cues), cnt_before)

        # Close-range camera yaw turn 16 -> 6 deg fires A6 release ping cleanly
        class _RelBackend(_LeadBackend):
            def __init__(self) -> None:
                super().__init__()
                self.releases = 0

            def play_release(self) -> None:
                self.releases += 1

        rb = _RelBackend()
        b2 = OnFootChimeBeacon(backend_factory=lambda: rb, clock=lambda: now[0], start_thread=False, beacon_mode='lead_guide')
        b2.set_enabled(True)
        yaw = 10.0
        b2.update_target(_close(16.0), suppressed=False, pose_fresh=True, camera_yaw_deg=yaw)
        for az in (14.0, 12.0, 10.0, 8.0, 6.0):
            now[0] += 0.04
            yaw += 2.0
            b2.update_target(_close(az), suppressed=False, pose_fresh=True, camera_yaw_deg=yaw)
        self.assertEqual(rb.releases, 1)
        b2.close()
        beacon.close()

    def test_sticky_pivot_sign_prevents_flip_flop_across_35_and_145_deg_boundaries(self) -> None:
        from elite_access.onfoot_beacon import STALE_TARGET_TIMEOUT_S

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

        now = [600.0]
        lb = _LeadBackend()
        beacon = OnFootChimeBeacon(backend_factory=lambda: lb, clock=lambda: now[0], start_thread=False, beacon_mode='lead_guide')
        beacon.set_enabled(True)

        def _t(az: float, tid: str = 'lift:1') -> OnFootTarget:
            return OnFootTarget(
                target_id=tid, category='elevator', kind='hangar_turbolift', name='1',
                local_xyz=(0.0, 0.0, 20.0), distance_m=20.0, azimuth_deg=az,
            )

        # Bug #1: Front/side target with forward_blocked=True NEVER flips pan opposite geometric azimuth!
        for az in (-10.0, -25.0, -36.0, -55.0):
            beacon.update_target(
                _t(az), suppressed=False, pose_fresh=True, allow_release_cue=False,
                forward_blocked=True, preferred_turn_sign=1,
            )
            now[0] += 0.60
            self.assertTrue(beacon.step())
            self.assertEqual((lb.cues[-1]['mode'], lb.cues[-1]['pan']), ('pivot', -1.0))

        # Rear hemisphere (>= 145 deg) latches turn sign cleanly across +/-180 deg wrap
        beacon.update_target(
            _t(170.0), suppressed=False, pose_fresh=True, allow_release_cue=False,
            forward_blocked=False, preferred_turn_sign=1,
        )
        now[0] += 0.60
        self.assertTrue(beacon.step())
        self.assertEqual((lb.cues[-1]['mode'], lb.cues[-1]['pan']), ('pivot', 1.0))
        beacon.update_target(
            _t(-170.0), suppressed=False, pose_fresh=True, allow_release_cue=False,
            forward_blocked=False, preferred_turn_sign=-1,
        )
        now[0] += 0.60
        self.assertTrue(beacon.step())
        self.assertEqual((lb.cues[-1]['mode'], lb.cues[-1]['pan']), ('pivot', 1.0))

        # Bug #2: Switching targets immediately resets sticky pivot sign (no leak onto new -125 deg target!)
        beacon.update_target(
            _t(-125.0, tid='lift:2'), suppressed=False, pose_fresh=True, allow_release_cue=False,
            forward_blocked=False, preferred_turn_sign=-1,
        )
        now[0] += 0.60
        self.assertTrue(beacon.step())
        self.assertEqual((lb.cues[-1]['mode'], lb.cues[-1]['pan']), ('pivot', -1.0))

        # Repeated pose_fresh=False sync updates MUST NOT refresh staleness timer past STALE_TARGET_TIMEOUT_S
        now[0] += STALE_TARGET_TIMEOUT_S - 0.5
        beacon.update_target(_t(10.0, tid='lift:2'), suppressed=False, pose_fresh=False, allow_release_cue=False)
        now[0] += 1.0
        beacon.update_target(_t(10.0, tid='lift:2'), suppressed=False, pose_fresh=False, allow_release_cue=False)
        self.assertFalse(beacon.step())

        beacon.close()

    def test_vendor_counter_final_los_avoids_false_forward_block_flip(self) -> None:
        from unittest.mock import patch
        from elite_access.onfoot_beacon import compute_lead_guide_hints_with_clearance
        from native.hubs.humanoid_state.views import HumanoidStateSnapshot, OnFootPlayerPose

        pose = OnFootPlayerPose(
            world_pos=(0.0, 0.0, 0.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0),
        )
        vendor_25 = OnFootTarget(
            target_id='v:apex', category='vendor', kind='apex', name='Arron Bass', role='Apex Interstellar',
            world_pos=(-0.4, 0.0, 2.47), local_xyz=(-0.4, 0.0, 2.47), distance_m=2.5, azimuth_deg=-10.0,
            has_exact_3d=True,
        )
        snap = HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=pose, targets=(vendor_25,))
        # 1. Vendor 2.5m ahead behind a 1.7m counter (s_fwd=0.8m, inter_cnt=0, az=-10 deg) -> NOT blocked!
        with patch('elite_access.onfoot_obstacle_grid.probe_local_clearance', return_value=(0.80, 2.5, 2.5)):
            blk, _sign, _l, _r = compute_lead_guide_hints_with_clearance(
                snap, steer_target=vendor_25, intermediate_waypoint_count=0,
            )
            self.assertFalse(blk)

        # 2. Real wall 0.45m ahead when vendor is 3.0m away -> STILL blocked!
        vendor_30 = OnFootTarget(
            target_id='v:apex', category='vendor', kind='apex', name='Arron Bass', role='Apex Interstellar',
            world_pos=(-0.5, 0.0, 2.96), local_xyz=(-0.5, 0.0, 2.96), distance_m=3.0, azimuth_deg=-10.0,
            has_exact_3d=True,
        )
        with patch('elite_access.onfoot_obstacle_grid.probe_local_clearance', return_value=(0.45, 2.5, 2.5)):
            blk_wall, _sign, _l, _r = compute_lead_guide_hints_with_clearance(
                snap, steer_target=vendor_30, intermediate_waypoint_count=0,
            )
            self.assertTrue(blk_wall)

        # 3. Dynamic PropNPC 0.9m ahead in front of vendor -> STILL blocked (never exempted)!
        snap_npc = HumanoidStateSnapshot(
            on_foot=True, zone='concourse', pose=pose, targets=(vendor_25,),
            dynamic_obstacles=((0.0, 0.0, 1.1, 0.45),),
        )
        def _probe_side_effect(*_args, dynamic_obstacles=(), **_kw):
            return (0.90, 2.5, 2.5) if dynamic_obstacles else (0.80, 2.5, 2.5)
        with patch('elite_access.onfoot_obstacle_grid.probe_local_clearance', side_effect=_probe_side_effect):
            blk_npc, _sign, _l, _r = compute_lead_guide_hints_with_clearance(
                snap_npc, steer_target=vendor_25, intermediate_waypoint_count=0,
            )
            self.assertTrue(blk_npc)


if __name__ == '__main__':
    unittest.main()
