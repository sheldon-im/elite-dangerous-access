"""A-note baseline Odyssey on-foot audio beacon (1D stereo lead-guide default + 3D HRTF).

Shares the process-global Synthizer WASAPI Context from ``spatial_beacon.py``.
Lead-guide default keeps the player centered on the live optimal path using pure stereo pan:
- Center (``|az| <= 6.5°``, forward clear): crisp single A5 (880 Hz) chime dead center.
- Gentle steer (``6.5° < |az| <= 45°``): half-step-lower G#5 single chime panned L/R.
- Sharp turn / wall ahead: warm G#5 calm double-ping panned hard L/R with poised cadence.
- Predictive A6 (1760 Hz) release ping fires once before crossing ``0°`` during turns.
"""
from __future__ import annotations

from collections import deque
import math
import threading
import time
from typing import Any, Callable

from elite_access.spatial_beacon import (
    DEFAULT_RADIUS,
    SAMPLE_RATE,
    _encode_wav_mono,
    acquire_synthizer_context,
    release_synthizer_context,
)
from native.hubs.humanoid_state.views import OnFootTarget

BASE_A_HZ = 880.0
RELEASE_CUE_HZ = BASE_A_HZ * 2.0  # A6 (1760 Hz), crisp +1 octave key-release ping
SEMITONE_RATIO = 2.0 ** (1.0 / 12.0)
FRONT_HEMISPHERE_MAX_DEG = 75.0
REAR_HEMISPHERE_MIN_DEG = 105.0
FRONT_ALIGN_CONE_DEG = 7.5

# Lead-guide 1D stereo localizer tuning (A5 center single ping, G#5 off-center / calm double-ping)
DEFAULT_BEACON_MODE = 'lead_guide'
LEAD_CENTER_DEADZONE_DEG = 6.5
LEAD_GENTLE_MAX_DEG = 45.0
LEAD_MIN_OFFCENTER_PAN = 0.34
LEAD_RETRIGGER_DEG = 12.0
LEAD_STEER_MIN_INTERVAL_S = 0.36
LEAD_PIVOT_MIN_INTERVAL_S = 0.50
LEAD_PIVOT_MAX_INTERVAL_S = 0.58
LEAD_CENTER_RETRIGGER_GAP_S = 0.14
LEAD_STEER_RETRIGGER_GAP_S = 0.24
LEAD_PIVOT_RETRIGGER_GAP_S = 0.28

MIN_INTERVAL_S = 0.24
MAX_INTERVAL_S = 0.56
MIN_GAIN = 0.28
MAX_GAIN = 0.80
CLOSE_DISTANCE_M = 1.5
FAR_DISTANCE_M = 40.0
STALE_TARGET_TIMEOUT_S = 3.0
TURN_RETRIGGER_DEG = 12.0
MIN_RETRIGGER_GAP_S = 0.11

RELEASE_LEAD_TIME_S = 0.18
RELEASE_MIN_LEAD_DEG = 8.5
RELEASE_MAX_LEAD_DEG = 34.0
RELEASE_ARM_MIN_AZ_DEG = 14.0
RELEASE_MIN_CLOSING_DPS = 25.0
RELEASE_COOLDOWN_S = 0.45
RELEASE_POST_CHIME_GAP_S = 0.14
_RELEASE_DT_MIN_S = 0.015
_RELEASE_DT_MAX_S = 0.35
_RELEASE_WINDOW_MIN_S = 0.08
_RELEASE_WINDOW_MAX_S = 0.28


def compute_release_lead_deg(closing_dps: float) -> float:
    """Predictive lead angle (deg before 0) for human reaction time during an active turn."""
    speed = max(0.0, float(closing_dps))
    return max(RELEASE_MIN_LEAD_DEG, min(RELEASE_MAX_LEAD_DEG, speed * RELEASE_LEAD_TIME_S))


def compute_chime_pitch_mode(az_deg: float) -> tuple[str, float]:
    """Classify azimuth into ``(mode, pitch_ratio)`` anchored on A-note baseline.

    Modes:
    - ``'aligned'`` (``|az| <= 10°``): bright 2-tone front alignment emphasis
    - ``'front'`` (``10° < |az| < 75°``): A# (+1 semitone)
    - ``'side'`` (``75° <= |az| <= 105°``): A (baseline 1.0)
    - ``'rear'`` (``|az| > 105°``): G# (-1 semitone)
    """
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


def compute_lead_guide_interval_s(
    distance_m: float, mode: str, *, az_deg: float | None = None,
) -> float:
    """Mode-aware lead-guide cadence so off-center & pivot cues stay calm and progress during turns."""
    base = compute_chime_interval_s(distance_m)
    if mode == 'pivot':
        if az_deg is None:
            return max(base, LEAD_PIVOT_MIN_INTERVAL_S)
        a = abs(((float(az_deg) + 180.0) % 360.0) - 180.0)
        u = max(0.0, min(1.0, (a - LEAD_GENTLE_MAX_DEG) / (180.0 - LEAD_GENTLE_MAX_DEG)))
        return max(base, round(LEAD_PIVOT_MIN_INTERVAL_S + u * (LEAD_PIVOT_MAX_INTERVAL_S - LEAD_PIVOT_MIN_INTERVAL_S), 4))
    if mode == 'steer':
        return max(base, LEAD_STEER_MIN_INTERVAL_S)
    return base


def compute_chime_gain(distance_m: float) -> float:
    """Chime gain in ``[MIN_GAIN, MAX_GAIN]`` (closer -> louder)."""
    prox = compute_proximity_factor(distance_m)
    return round(MIN_GAIN + (prox ** 0.9) * (MAX_GAIN - MIN_GAIN), 4)


def magnify_drift_azimuth_deg(az_deg: float) -> float:
    """Smoothly widen off-center front azimuths in HRTF so left/right drift reads clearly without a harsh jump."""
    az = ((float(az_deg) + 180.0) % 360.0) - 180.0
    a = abs(az)
    if a <= FRONT_ALIGN_CONE_DEG or a >= FRONT_HEMISPHERE_MAX_DEG:
        return az
    sign = 1.0 if az >= 0.0 else -1.0
    u = (a - FRONT_ALIGN_CONE_DEG) / (FRONT_HEMISPHERE_MAX_DEG - FRONT_ALIGN_CONE_DEG)
    boosted = 11.0 + (FRONT_HEMISPHERE_MAX_DEG - 11.0) * (u ** 0.78)
    return sign * min(FRONT_HEMISPHERE_MAX_DEG, boosted)


def compute_lead_guide_pan(az_deg: float) -> float:
    """Map signed relative steering error (deg) into unmistakable 1D stereo pan ``[-1.0, +1.0]``."""
    az = ((float(az_deg) + 180.0) % 360.0) - 180.0
    a = abs(az)
    if a <= LEAD_CENTER_DEADZONE_DEG:
        return 0.0
    sign = 1.0 if az >= 0.0 else -1.0
    if a >= LEAD_GENTLE_MAX_DEG:
        return sign
    u = (a - LEAD_CENTER_DEADZONE_DEG) / (LEAD_GENTLE_MAX_DEG - LEAD_CENTER_DEADZONE_DEG)
    pan = LEAD_MIN_OFFCENTER_PAN + (1.0 - LEAD_MIN_OFFCENTER_PAN) * (u ** 0.78)
    return sign * min(1.0, pan)


def compute_lead_guide_cue(
    az_deg: float,
    *,
    forward_blocked: bool = False,
    preferred_turn_sign: int = 0,
) -> tuple[str, float, float, bool]:
    """Classify relative path steering error into ``(mode, pitch_ratio, stereo_pan, double_ping)``.

    Modes (keeping A5 center + half-step-lower G#5 with matched bell timbre):
    - ``'center'`` (``|az| <= 6.5°`` and forward clear): A5 (1.0), center pan (0.0), single ping.
    - ``'steer'`` (``6.5° < |az| <= 45°`` and forward clear): G#5 (-1 semitone), curved L/R pan, single ping.
    - ``'pivot'`` (``|az| > 45°`` or forward wall/obstacle): G#5 (-1 semitone), hard L/R pan, gentle double-ping.
    """
    az = ((float(az_deg) + 180.0) % 360.0) - 180.0
    a = abs(az)
    g_sharp = 1.0 / SEMITONE_RATIO
    if a <= LEAD_CENTER_DEADZONE_DEG and not forward_blocked:
        return 'center', 1.0, 0.0, False
    if a <= LEAD_GENTLE_MAX_DEG and not forward_blocked:
        return 'steer', g_sharp, compute_lead_guide_pan(az), False
    if (a >= 145.0 or (forward_blocked and a < 12.0)) and preferred_turn_sign in (-1, 1):
        sign = float(preferred_turn_sign)
    else:
        sign = 1.0 if az >= 0.0 else -1.0
    extra_semi = max(0.0, min(1.0, (a - LEAD_GENTLE_MAX_DEG) / (180.0 - LEAD_GENTLE_MAX_DEG)))
    return 'pivot', g_sharp / (SEMITONE_RATIO ** extra_semi), sign, True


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
    return (
        (lx / mag) * radius,
        (lz / mag) * radius,
        (ly / mag) * radius,
    )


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


_BELL_HARMONICS: tuple[tuple[float, float, float], ...] = (
    (1.0, 0.78, 0.0),
    (0.5, 0.14, 7.0),
    (2.0, 0.16, 16.0),
    (3.0, 0.05, 24.0),
)


def synth_clear_chime_wav(freq_hz: float = BASE_A_HZ, *, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a single crystal-clear harmonic bell chime centered on ``freq_hz`` (A5)."""
    samples = [0.0] * int(sample_rate * 0.24)
    _mix_tone_pulse(samples, sample_rate, 0.0, 0.24, freq_hz, 11.5, 0.008, 0.055, _BELL_HARMONICS)
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.72)


_DOUBLE_BELL_HARMONICS: tuple[tuple[float, float, float], ...] = (
    (1.0, 0.80, 0.0),
    (0.5, 0.18, 6.5),
    (2.0, 0.10, 18.0),
    (3.0, 0.025, 26.0),
)


def synth_double_ping_wav(freq_hz: float = BASE_A_HZ, *, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a calm, poised double-ping sharing ``synth_clear_chime_wav`` bell timbre."""
    samples = [0.0] * int(sample_rate * 0.33)
    _mix_tone_pulse(samples, sample_rate, 0.0, 0.16, freq_hz, 12.0, 0.010, 0.045, _DOUBLE_BELL_HARMONICS, 1.0)
    _mix_tone_pulse(samples, sample_rate, 0.125, 0.205, freq_hz, 10.5, 0.010, 0.055, _DOUBLE_BELL_HARMONICS, 0.74)
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.66)


def synth_aligned_two_tone_wav(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a crisp bright 2-tone emphasis chime (A#5 -> D#6) when facing straight at target."""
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
    """Real-time Synthizer 3D HRTF one-shot chime backend sharing the process Context."""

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
        self._fire(buf, None, gain, pitch_ratio, (0.44 if double_ping else 0.34), pan=pan, monophonic_directional=True)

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


def _default_backend_factory() -> SynthizerChimeBackend:
    return SynthizerChimeBackend(
        chime_wav=synth_clear_chime_wav(BASE_A_HZ),
        aligned_wav=synth_aligned_two_tone_wav(),
        arrival_wav=synth_arrival_cue_wav(),
        waypoint_wav=synth_waypoint_cue_wav(),
        release_wav=synth_release_cue_wav(),
        double_wav=synth_double_ping_wav(BASE_A_HZ),
    )


class OnFootChimeBeacon:
    """Thread-safe timed A-note beacon (1D stereo lead-guide default, optional 3D HRTF)."""

    def __init__(
        self,
        *,
        backend_factory: Callable[[], Any] | None = None,
        clock: Callable[[], float] | None = None,
        start_thread: bool = True,
        beacon_mode: str = DEFAULT_BEACON_MODE,
    ) -> None:
        self._backend_factory = backend_factory or _default_backend_factory
        self._clock = clock or time.monotonic
        self._beacon_mode = beacon_mode if beacon_mode in ('lead_guide', 'hrtf_3d') else DEFAULT_BEACON_MODE
        self._lock = threading.RLock()
        self._backend: Any = None
        self._backend_failed = False
        self._enabled = False
        self._hard_suppressed = False
        self._directional_muted = False
        self._target: OnFootTarget | None = None
        self._target_updated_at: float = 0.0
        self._next_chime_at: float = 0.0
        self._last_chime_mono: float = 0.0
        self._last_chime_az_deg: float | None = None
        self._last_aligned: bool = False
        self._last_mode: str = ''
        self._forward_blocked: bool = False
        self._preferred_turn_sign: int = 0
        self._sticky_pivot_sign: int = 0
        self._prev_az_deg: float | None = None
        self._prev_az_time: float = 0.0
        self._az_history: deque[tuple[float, float]] = deque(maxlen=8)
        self._release_armed: bool = False
        self._last_release_mono: float = -10.0
        self._closed = False
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        if start_thread:
            self._thread = threading.Thread(
                target=self._run_loop, name='onfoot-chime-beacon', daemon=True,
            )
            self._thread.start()

    @property
    def _suppressed(self) -> bool:
        return self._hard_suppressed or self._directional_muted

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def _ensure_backend(self) -> Any:
        if self._backend is not None:
            return self._backend
        if self._backend_failed or self._closed:
            return None
        try:
            self._backend = self._backend_factory()
        except Exception:
            self._backend_failed = True
            self._backend = None
        return self._backend

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            was = self._enabled
            self._enabled = bool(enabled)
            if self._enabled and not was:
                self._next_chime_at = 0.0
                self._prev_az_deg = None
                self._prev_az_time = 0.0
                self._az_history.clear()
                self._release_armed = False

    def update_target(
        self,
        target: OnFootTarget | None,
        *,
        suppressed: bool = False,
        hard_suppressed: bool | None = None,
        directional_muted: bool | None = None,
        pose_fresh: bool = True,
        allow_release_cue: bool = True,
        forward_blocked: bool | None = False,
        preferred_turn_sign: int | None = 0,
    ) -> None:
        now = self._clock()
        release_backend = None
        stop_dir_backend = None
        with self._lock:
            prev_id = self._target.target_id if self._target is not None else None
            prev_dir_sup = self._hard_suppressed or self._directional_muted
            self._target = target
            self._hard_suppressed = bool(suppressed) if hard_suppressed is None else bool(hard_suppressed)
            self._directional_muted = bool(directional_muted) if directional_muted is not None else False
            if (self._hard_suppressed or self._directional_muted) and not prev_dir_sup:
                stop_dir_backend = self._backend
            if forward_blocked is not None:
                self._forward_blocked = bool(forward_blocked)
            if preferred_turn_sign is not None:
                self._preferred_turn_sign = preferred_turn_sign if preferred_turn_sign in (-1, 1) else 0
            if target is None:
                self._prev_az_deg = None
                self._prev_az_time = 0.0
                self._az_history.clear()
                self._release_armed = False
                self._sticky_pivot_sign = 0
                self._last_mode = ''
                return
            self._target_updated_at = now
            cur_az = ((float(target.azimuth_deg) + 180.0) % 360.0) - 180.0
            abs_cur = abs(cur_az)
            if abs_cur >= 145.0 or (self._forward_blocked and abs_cur < 12.0):
                if self._sticky_pivot_sign not in (-1, 1):
                    if self._preferred_turn_sign in (-1, 1):
                        self._sticky_pivot_sign = self._preferred_turn_sign
                    else:
                        self._sticky_pivot_sign = 1 if cur_az >= 0.0 else -1
            elif abs_cur <= 105.0 and not self._forward_blocked:
                self._sticky_pivot_sign = 0
            if target.target_id != prev_id:
                # Immediate acoustic feedback when switching target
                self._next_chime_at = 0.0
                self._last_chime_az_deg = None
                self._last_aligned = False
                self._last_mode = ''
                self._prev_az_deg = cur_az
                self._prev_az_time = now
                self._az_history.clear()
                self._az_history.append((now, cur_az))
                self._release_armed = abs_cur >= RELEASE_ARM_MIN_AZ_DEG
                return

            if pose_fresh:
                # Predictive high-pitched key-release cue: uses a short rolling window (~80-280ms)
                # so damped PWM turning (24ms ON / 64ms OFF) measures smooth true angular velocity.
                if self._enabled and not self._suppressed and not self._closed:
                    if abs_cur >= RELEASE_ARM_MIN_AZ_DEG and allow_release_cue:
                        self._release_armed = True
                    ref_t, ref_az = self._prev_az_time, self._prev_az_deg
                    for ht, haz in self._az_history:
                        span = now - ht
                        if _RELEASE_WINDOW_MIN_S <= span <= _RELEASE_WINDOW_MAX_S:
                            ref_t, ref_az = ht, haz
                            break
                    if allow_release_cue and ref_az is not None and ref_t > 0.0:
                        dt = now - ref_t
                        if _RELEASE_DT_MIN_S <= dt <= _RELEASE_DT_MAX_S:
                            delta = ((cur_az - ref_az + 180.0) % 360.0) - 180.0
                            yaw_vel_dps = delta / dt
                            closing_toward_zero = (ref_az * yaw_vel_dps) < 0.0
                            closing_dps = abs(yaw_vel_dps) if closing_toward_zero else 0.0
                            crossed_zero = (
                                self._prev_az_deg is not None
                                and (self._prev_az_deg * cur_az) <= 0.0
                                and abs(self._prev_az_deg) >= 6.0
                                and abs(((cur_az - self._prev_az_deg + 180.0) % 360.0) - 180.0) < 120.0
                            )
                            if (
                                self._release_armed
                                and closing_dps >= RELEASE_MIN_CLOSING_DPS
                                and (now - self._last_release_mono) >= RELEASE_COOLDOWN_S
                            ):
                                lead_deg = compute_release_lead_deg(closing_dps)
                                if abs_cur <= lead_deg or crossed_zero:
                                    self._release_armed = False
                                    self._last_release_mono = now
                                    self._next_chime_at = max(self._next_chime_at, now + RELEASE_POST_CHIME_GAP_S)
                                    release_backend = self._ensure_backend()
                self._prev_az_deg = cur_az
                self._prev_az_time = now
                self._az_history.append((now, cur_az))

            if self._enabled and not self._suppressed and self._last_chime_az_deg is not None and release_backend is None:
                az_delta = abs(((cur_az - self._last_chime_az_deg + 180.0) % 360.0) - 180.0)
                if self._beacon_mode == 'lead_guide':
                    eff_sign = self._sticky_pivot_sign or self._preferred_turn_sign
                    cur_mode, _, _, _ = compute_lead_guide_cue(
                        cur_az, forward_blocked=self._forward_blocked, preferred_turn_sign=eff_sign,
                    )
                    mode_changed = bool(self._last_mode and cur_mode != self._last_mode)
                    retrigger_deg = LEAD_RETRIGGER_DEG
                    if cur_mode == 'center' and mode_changed:
                        gap_s = LEAD_CENTER_RETRIGGER_GAP_S
                    elif cur_mode == 'pivot' or self._last_mode == 'pivot':
                        gap_s = LEAD_PIVOT_RETRIGGER_GAP_S
                    else:
                        gap_s = LEAD_STEER_RETRIGGER_GAP_S
                else:
                    mode, _ = compute_chime_pitch_mode(cur_az)
                    mode_changed = (mode == 'aligned') != self._last_aligned
                    retrigger_deg = TURN_RETRIGGER_DEG
                    gap_s = MIN_RETRIGGER_GAP_S
                if mode_changed or az_delta >= retrigger_deg:
                    earliest = max(now, self._last_chime_mono + gap_s)
                    if earliest < self._next_chime_at:
                        self._next_chime_at = earliest

        if stop_dir_backend is not None:
            self._call_backend(stop_dir_backend, 'stop_directional')
        if release_backend is not None:
            self._call_backend(release_backend, 'play_release')

    @staticmethod
    def _call_backend(backend: Any, method: str) -> None:
        fn = getattr(backend, method, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def trigger_immediate(self) -> None:
        """Schedule the next chime immediately (used right after a player fine-turn tap)."""
        with self._lock:
            if self._enabled and not self._suppressed and self._target is not None:
                self._next_chime_at = 0.0

    def play_arrival_cue(self) -> None:
        with self._lock:
            if self._closed or self._hard_suppressed:
                return
            backend = self._ensure_backend()
        if backend is not None:
            self._call_backend(backend, 'play_arrival')

    def play_waypoint_cue(self) -> None:
        with self._lock:
            if self._closed or self._hard_suppressed:
                return
            backend = self._ensure_backend()
        if backend is not None:
            self._call_backend(backend, 'play_waypoint')

    def step(self) -> bool:
        """Evaluate one scheduler tick; returns True if a chime was emitted."""
        now = self._clock()
        with self._lock:
            if self._closed or not self._enabled or self._suppressed:
                return False
            tgt = self._target
            if tgt is None:
                return False
            if self._target_updated_at > 0.0 and (now - self._target_updated_at) > STALE_TARGET_TIMEOUT_S:
                return False
            if now < self._next_chime_at:
                return False
            backend = self._ensure_backend()
            if backend is None:
                return False
            gain = compute_chime_gain(tgt.distance_m)
            interval_s = compute_chime_interval_s(tgt.distance_m)
            lead_mode = self._beacon_mode == 'lead_guide'
            pan = 0.0
            double_ping = False
            if lead_mode:
                eff_sign = self._sticky_pivot_sign or self._preferred_turn_sign
                mode, pitch_ratio, pan, double_ping = compute_lead_guide_cue(
                    tgt.azimuth_deg, forward_blocked=self._forward_blocked, preferred_turn_sign=eff_sign,
                )
                interval_s = compute_lead_guide_interval_s(tgt.distance_m, mode, az_deg=tgt.azimuth_deg)
                pos = (pan * DEFAULT_RADIUS, DEFAULT_RADIUS, 0.0)
                self._last_mode = mode
                self._last_aligned = (mode == 'center')
            else:
                mode, pitch_ratio = compute_chime_pitch_mode(tgt.azimuth_deg)
                ux, uy, uz = tgt.unit_local_xyz
                horiz = math.hypot(ux, uz)
                if horiz > 1e-4 and mode == 'front':
                    mag_az = math.radians(magnify_drift_azimuth_deg(tgt.azimuth_deg))
                    unit_audio = (math.sin(mag_az) * horiz, uy, math.cos(mag_az) * horiz)
                else:
                    unit_audio = (ux, uy, uz)
                pos = local_to_synthizer_pos(unit_audio)
                self._last_mode = mode
                self._last_aligned = (mode == 'aligned')
            self._next_chime_at = now + interval_s
            self._last_chime_mono = now
            self._last_chime_az_deg = tgt.azimuth_deg

        try:
            if lead_mode and callable(getattr(backend, 'play_lead_guide', None)):
                backend.play_lead_guide(
                    pan=pan, gain=gain, pitch_ratio=pitch_ratio, double_ping=double_ping, mode=mode,
                )
            else:
                backend.play_chime(
                    position=pos, gain=gain, pitch_ratio=pitch_ratio,
                    aligned=(mode in ('aligned', 'center')),
                )
            return True
        except Exception:
            return False

    def _run_loop(self) -> None:
        while not self._stop_evt.wait(0.015):
            self.step()

    def stop(self) -> None:
        with self._lock:
            self._enabled = False
            self._target = None
            backend = self._backend
        if backend is not None:
            self._call_backend(backend, 'stop_directional')

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._enabled = False
            self._target = None
            backend = self._backend
            self._backend = None
        self._stop_evt.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.5)
        if backend is not None:
            self._call_backend(backend, 'close')
