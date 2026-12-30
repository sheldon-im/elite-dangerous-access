"""Audio waveform synthesis and Synthizer backend for the Odyssey on-foot beacon.

Extracted from ``onfoot_beacon.py`` to keep both modules compact and focused.
Implements Request #67 matched bell harmonics (8 ms attack, peak_target 0.70):
- Single ping (0.205 s, A5 880.0 Hz / G#5 830.6 Hz at 0.217 s real duration)
- Compact non-truncating double-ping (0.265 s total, 0.281 s real duration at G#5)
"""
from __future__ import annotations

import threading
import time
import math
from typing import Any

from elite_access.spatial_beacon import (
    DEFAULT_RADIUS,
    SAMPLE_RATE,
    _encode_wav_mono,
    acquire_synthizer_context,
    release_synthizer_context,
)

BASE_A_HZ = 880.0
RELEASE_CUE_HZ = BASE_A_HZ * 2.0  # A6 (1760 Hz), crisp +1 octave key-release ping
SEMITONE_RATIO = 2.0 ** (1.0 / 12.0)
FRONT_HEMISPHERE_MAX_DEG = 75.0
REAR_HEMISPHERE_MIN_DEG = 105.0
FRONT_ALIGN_CONE_DEG = 7.5
MIN_INTERVAL_S = 0.24
MAX_INTERVAL_S = 0.56
MIN_GAIN = 0.28
MAX_GAIN = 0.80
CLOSE_DISTANCE_M = 1.5
FAR_DISTANCE_M = 40.0

# Request #67 identical bell overtone profile shared by single and double pings.
BELL_HARMONICS: tuple[tuple[float, float, float], ...] = (
    (1.0, 0.79, 0.0),
    (0.5, 0.14, 7.0),
    (2.0, 0.15, 16.0),
    (3.0, 0.045, 24.0),
)
BELL_ATTACK_S = 0.008
BELL_PEAK_TARGET = 0.70

SINGLE_PING_DURATION_S = 0.205
DOUBLE_PING_FIRST_DUR_S = 0.125
DOUBLE_PING_SECOND_START_S = 0.110
DOUBLE_PING_SECOND_DUR_S = 0.155
DOUBLE_PING_TOTAL_S = 0.265


def _mix_tone_pulse(
    samples: list[float],
    sample_rate: int,
    start_t: float,
    ndur: float,
    freq_hz: float,
    decay: float,
    att_s: float,
    rel_s: float,
    harmonics: tuple[tuple[float, float, float], ...],
    amp: float = 1.0,
) -> None:
    """Add one smooth cosine-windowed harmonic bell pulse into ``samples``."""
    n = len(samples)
    s0 = int(start_t * sample_rate)
    sn = int(ndur * sample_rate)
    att = max(1, int(att_s * sample_rate))
    rel = max(1, int(rel_s * sample_rate))
    two_pi = 2.0 * math.pi
    for j in range(sn):
        idx = s0 + j
        if idx >= n:
            break
        t_s = j / sample_rate
        env = math.exp(-decay * t_s)
        if j < att:
            env *= 0.5 * (1.0 - math.cos(math.pi * j / att))
        elif j > sn - rel:
            env *= 0.5 * (1.0 - math.cos(math.pi * (sn - j) / rel))
        v = 0.0
        for mult, weight, h_decay in harmonics:
            h_env = math.exp(-h_decay * t_s) if h_decay > 0.0 else 1.0
            v += weight * h_env * math.sin(two_pi * (freq_hz * mult) * t_s)
        samples[idx] += v * env * amp


def synth_clear_chime_wav(freq_hz: float = BASE_A_HZ, *, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a single 0.205 s harmonic bell chime centered on ``freq_hz`` (A5)."""
    samples = [0.0] * int(round(sample_rate * SINGLE_PING_DURATION_S))
    _mix_tone_pulse(
        samples, sample_rate, 0.0, SINGLE_PING_DURATION_S, freq_hz,
        12.5, BELL_ATTACK_S, 0.050, BELL_HARMONICS, 1.0,
    )
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=BELL_PEAK_TARGET)


def synth_double_ping_wav(freq_hz: float = BASE_A_HZ, *, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a compact 0.265 s double-ping sharing identical bell timbre with ``synth_clear_chime_wav``."""
    samples = [0.0] * int(round(sample_rate * DOUBLE_PING_TOTAL_S))
    _mix_tone_pulse(
        samples, sample_rate, 0.0, DOUBLE_PING_FIRST_DUR_S, freq_hz,
        13.0, BELL_ATTACK_S, 0.035, BELL_HARMONICS, 1.0,
    )
    _mix_tone_pulse(
        samples, sample_rate, DOUBLE_PING_SECOND_START_S, DOUBLE_PING_SECOND_DUR_S, freq_hz,
        11.5, BELL_ATTACK_S, 0.050, BELL_HARMONICS, 0.78,
    )
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=BELL_PEAK_TARGET)


def synth_aligned_two_tone_wav(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a crisp bright 2-tone emphasis chime (A#5 -> D#6) for optional 3D HRTF mode."""
    samples = [0.0] * int(sample_rate * 0.28)
    a_sharp = BASE_A_HZ * SEMITONE_RATIO
    d_sharp = a_sharp * (2.0 ** (5.0 / 12.0))
    harm = ((1.0, 0.80, 0.0), (2.0, 0.15, 15.0), (3.0, 0.04, 24.0))
    _mix_tone_pulse(samples, sample_rate, 0.0, 0.13, a_sharp, 12.0, 0.007, 0.045, harm)
    _mix_tone_pulse(samples, sample_rate, 0.075, 0.19, d_sharp, 12.0, 0.007, 0.045, harm)
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.70)


def synth_arrival_cue_wav(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a gentle warm range-entry arrival cue (E5 -> A5)."""
    samples = [0.0] * int(sample_rate * 0.34)
    e5 = BASE_A_HZ * (2.0 ** (-5.0 / 12.0))
    harm = ((1.0, 0.86, 0.0), (2.0, 0.12, 12.0))
    _mix_tone_pulse(samples, sample_rate, 0.0, 0.15, e5, 8.5, 0.012, 0.065, harm)
    _mix_tone_pulse(samples, sample_rate, 0.095, 0.23, BASE_A_HZ, 8.5, 0.012, 0.065, harm)
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.64)


def synth_waypoint_cue_wav(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a soft airy corner/waypoint-cleared cue (A5 -> C#6)."""
    samples = [0.0] * int(sample_rate * 0.24)
    cs6 = BASE_A_HZ * (2.0 ** (4.0 / 12.0))
    harm = ((1.0, 0.88, 0.0), (2.0, 0.10, 16.0))
    _mix_tone_pulse(samples, sample_rate, 0.0, 0.10, BASE_A_HZ, 12.0, 0.010, 0.050, harm)
    _mix_tone_pulse(samples, sample_rate, 0.065, 0.16, cs6, 12.0, 0.010, 0.050, harm)
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.52)


def synth_release_cue_wav(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a crisp, airy single high-pitched key-release timing ping (A6 = 1760 Hz)."""
    samples = [0.0] * int(sample_rate * 0.14)
    harm = ((1.0, 0.86, 0.0), (1.5, 0.14, 30.0))
    _mix_tone_pulse(samples, sample_rate, 0.0, 0.14, RELEASE_CUE_HZ, 22.0, 0.004, 0.035, harm)
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.68)


class SynthizerChimeBackend:
    """Real-time Synthizer 3D HRTF / 1D stereo one-shot chime backend sharing the process Context."""

    def __init__(
        self,
        *,
        chime_wav: bytes,
        aligned_wav: bytes,
        arrival_wav: bytes,
        waypoint_wav: bytes | None = None,
        release_wav: bytes | None = None,
        double_wav: bytes | None = None,
    ) -> None:
        sy, ctx = acquire_synthizer_context()
        self._sy = sy
        self._ctx = ctx
        self._voice_lock = threading.Lock()
        self._closed = False
        self._active: list[tuple[float, Any, Any]] = []
        self._directional_voice: tuple[float, Any, Any] | None = None
        self._chime_buf = self._aligned_buf = self._arrival_buf = None
        self._waypoint_buf = self._release_buf = self._double_buf = None
        try:
            self._chime_buf = sy.Buffer.from_encoded_data(chime_wav)
            self._aligned_buf = sy.Buffer.from_encoded_data(aligned_wav)
            self._arrival_buf = sy.Buffer.from_encoded_data(arrival_wav)
            if waypoint_wav:
                self._waypoint_buf = sy.Buffer.from_encoded_data(waypoint_wav)
            if release_wav:
                self._release_buf = sy.Buffer.from_encoded_data(release_wav)
            if double_wav:
                self._double_buf = sy.Buffer.from_encoded_data(double_wav)
        except Exception:
            for obj in (
                self._chime_buf, self._aligned_buf, self._arrival_buf,
                self._waypoint_buf, self._release_buf, self._double_buf,
            ):
                if obj is not None:
                    try:
                        obj.dec_ref()
                    except Exception:
                        pass
            release_synthizer_context()
            raise

    @staticmethod
    def _dispose_voice(src: Any, gen: Any) -> None:
        try:
            src.remove_generator(gen)
        except Exception:
            pass
        for obj in (gen, src):
            try:
                obj.dec_ref()
            except Exception:
                pass

    def _stop_directional_locked(self) -> None:
        cur = self._directional_voice
        if cur is not None:
            self._directional_voice = None
            self._dispose_voice(cur[1], cur[2])

    def _reap_locked(self) -> None:
        now = time.monotonic()
        if self._directional_voice is not None and now >= self._directional_voice[0]:
            self._stop_directional_locked()
        keep = []
        for exp, src, gen in self._active:
            if now >= exp:
                self._dispose_voice(src, gen)
            else:
                keep.append((exp, src, gen))
        self._active = keep

    def _fire(
        self,
        buf: Any,
        position: tuple[float, float, float] | None,
        gain: float,
        pitch_bend: float,
        ttl_s: float,
        *,
        pan: float | None = None,
        monophonic_directional: bool = False,
    ) -> None:
        with self._voice_lock:
            if self._closed or buf is None:
                return
            self._reap_locked()
            if monophonic_directional:
                self._stop_directional_locked()
            if pan is not None:
                src = self._sy.ScalarPannedSource(self._ctx, self._sy.PannerStrategy.STEREO)
                src.panning_scalar.value = max(-1.0, min(1.0, float(pan)))
            else:
                src = self._sy.Source3D(self._ctx, self._sy.PannerStrategy.HRTF)
                src.position.value = position or (0.0, DEFAULT_RADIUS, 0.0)
            src.gain.value = max(0.0, min(1.0, float(gain)))
            gen = self._sy.BufferGenerator(self._ctx)
            gen.buffer.value = buf
            gen.looping.value = False
            gen.pitch_bend.value = max(0.5, min(2.0, float(pitch_bend)))
            src.add_generator(gen)
            entry = (time.monotonic() + ttl_s, src, gen)
            if monophonic_directional:
                self._directional_voice = entry
            else:
                self._active.append(entry)

    def stop_directional(self) -> None:
        with self._voice_lock:
            self._stop_directional_locked()

    def play_lead_guide(
        self, *, pan: float, gain: float, pitch_ratio: float, double_ping: bool, mode: str = 'steer',
    ) -> None:
        buf = self._double_buf if (double_ping and self._double_buf is not None) else self._chime_buf
        self._fire(
            buf,
            None,
            gain,
            pitch_ratio,
            (0.42 if double_ping else 0.34),
            pan=pan,
            monophonic_directional=True,
        )

    def play_chime(
        self, *, position: tuple[float, float, float], gain: float, pitch_ratio: float, aligned: bool,
    ) -> None:
        if aligned:
            self._fire(self._aligned_buf, position, gain, 1.0, 0.42, monophonic_directional=True)
        else:
            self._fire(self._chime_buf, position, gain, pitch_ratio, 0.36, monophonic_directional=True)

    def play_arrival(self) -> None:
        self._fire(self._arrival_buf, (0.0, DEFAULT_RADIUS, 0.0), 0.62, 1.0, 0.48)

    def play_waypoint(self) -> None:
        if self._waypoint_buf is not None:
            self._fire(self._waypoint_buf, (0.0, DEFAULT_RADIUS, 0.0), 0.42, 1.0, 0.34)

    def play_release(self) -> None:
        if self._release_buf is not None:
            self.stop_directional()
            self._fire(self._release_buf, (0.0, DEFAULT_RADIUS, 0.0), 0.66, 1.0, 0.24)

    def close(self) -> None:
        with self._voice_lock:
            if self._closed:
                return
            self._closed = True
            self._stop_directional_locked()
            for _exp, src, gen in self._active:
                self._dispose_voice(src, gen)
            self._active.clear()
            for obj in (
                self._chime_buf, self._aligned_buf, self._arrival_buf,
                self._waypoint_buf, self._release_buf, self._double_buf,
            ):
                if obj is not None:
                    try:
                        obj.dec_ref()
                    except Exception:
                        pass
        release_synthizer_context()


def default_backend_factory() -> SynthizerChimeBackend:
    return SynthizerChimeBackend(
        chime_wav=synth_clear_chime_wav(BASE_A_HZ),
        aligned_wav=synth_aligned_two_tone_wav(),
        arrival_wav=synth_arrival_cue_wav(),
        waypoint_wav=synth_waypoint_cue_wav(),
        release_wav=synth_release_cue_wav(),
        double_wav=synth_double_ping_wav(BASE_A_HZ),
    )


def compute_chime_pitch_mode(az_deg: float) -> tuple[str, float]:
    """Classify azimuth into ``(mode, pitch_ratio)`` for legacy 3D HRTF mode."""
    az = abs(((float(az_deg) + 180.0) % 360.0) - 180.0)
    if az <= FRONT_ALIGN_CONE_DEG:
        return 'aligned', SEMITONE_RATIO
    if az < FRONT_HEMISPHERE_MAX_DEG:
        return 'front', SEMITONE_RATIO
    if az <= REAR_HEMISPHERE_MIN_DEG:
        return 'side', 1.0
    return 'rear', 1.0 / SEMITONE_RATIO


def compute_proximity_factor(distance_m: float) -> float:
    """Map target distance in meters to ``[0.0 (far), 1.0 (close)]``."""
    d = max(CLOSE_DISTANCE_M, min(FAR_DISTANCE_M, float(distance_m)))
    return 1.0 - (d - CLOSE_DISTANCE_M) / (FAR_DISTANCE_M - CLOSE_DISTANCE_M)


def compute_chime_interval_s(distance_m: float) -> float:
    """Chime repetition period in seconds (closer -> faster cadence)."""
    prox = compute_proximity_factor(distance_m)
    curved = prox ** 1.15
    return round(MAX_INTERVAL_S - curved * (MAX_INTERVAL_S - MIN_INTERVAL_S), 4)


def compute_chime_gain(distance_m: float) -> float:
    """Chime gain in ``[MIN_GAIN, MAX_GAIN]`` (closer -> louder)."""
    prox = compute_proximity_factor(distance_m)
    return round(MIN_GAIN + (prox ** 0.9) * (MAX_GAIN - MIN_GAIN), 4)


def magnify_drift_azimuth_deg(az_deg: float) -> float:
    """Smoothly widen off-center front azimuths in HRTF so left/right drift reads clearly."""
    az = ((float(az_deg) + 180.0) % 360.0) - 180.0
    a = abs(az)
    if a <= FRONT_ALIGN_CONE_DEG or a >= FRONT_HEMISPHERE_MAX_DEG:
        return az
    sign = 1.0 if az >= 0.0 else -1.0
    u = (a - FRONT_ALIGN_CONE_DEG) / (FRONT_HEMISPHERE_MAX_DEG - FRONT_ALIGN_CONE_DEG)
    boosted = 11.0 + (FRONT_HEMISPHERE_MAX_DEG - 11.0) * (u ** 0.78)
    return sign * min(FRONT_HEMISPHERE_MAX_DEG, boosted)


def local_to_synthizer_pos(
    unit_local_xyz: tuple[float, float, float],
    *,
    radius: float = DEFAULT_RADIUS,
) -> tuple[float, float, float]:
    """Map player-local ``(right, up, forward)`` to Synthizer Z-up ``(X=right, Y=forward, Z=up)``."""
    lx, ly, lz = unit_local_xyz
    mag = math.sqrt(lx * lx + ly * ly + lz * lz)
    if mag < 1e-4:
        return (0.0, radius, 0.0)
    return ((lx / mag) * radius, (lz / mag) * radius, (ly / mag) * radius)
