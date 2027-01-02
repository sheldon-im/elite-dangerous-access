"""60 Hz continuous Vernier stereo guidance math, waveforms, and Synthizer backend.

Implements zero-sign-inversion pan mapping (strictly driven by geometric error ``az_deg``),
monotonic pitch convergence to tonic G4 (392 Hz), 4-tick sign-pure OLS ``t_zero`` predictive
release cues, Controllability Bound acquire sizing, and Choice 1A Walk-Hold assurance ticks.
"""
from __future__ import annotations

import math
import threading
import time
from typing import Any, Sequence

from elite_access.onfoot_beacon_audio import (
    BASE_A_HZ,
    SynthizerChimeBackend,
    _mix_tone_pulse,
    synth_aligned_two_tone_wav,
    synth_arrival_cue_wav,
    synth_clear_chime_wav,
    synth_double_ping_wav,
    synth_release_cue_wav,
    synth_waypoint_cue_wav,
)
from elite_access.spatial_beacon import DEFAULT_RADIUS, SAMPLE_RATE, _encode_wav_mono

VERNIER_TONIC_HZ = 392.0  # Warm G4 tonic at 0 deg; 180 deg drops 8 semitones (~247 Hz B3).
VERNIER_THETA_P_DEG = 28.0
VERNIER_REAR_TREMOLO_HZ = 4.5
VERNIER_LOCK_FADE_S = 0.06
VERNIER_WALK_TICK_MIN_S = 1.00
VERNIER_WALK_TICK_MAX_S = 1.20
VERNIER_WALL_ALERT_COOLDOWN_S = 0.75
_VERNIER_LOOP_SECONDS = 1.0
_VERNIER_HARMONICS: tuple[tuple[float, float], ...] = ((1.0, 0.78), (2.0, 0.16), (3.0, 0.06))


def _wrap_deg(deg: float) -> float:
    return ((float(deg) + 180.0) % 360.0) - 180.0


def compute_controllable_acquire_deg(
    omega_dps: float,
    *,
    t_tap_min_s: float = 0.065,
    sigma_t_s: float = 0.028,
    sigma_sys_s: float = 0.008,
) -> float:
    """Compute smallest human-achievable acquire deadband (deg) from measured yaw speed."""
    w = abs(float(omega_dps))
    min_tap = 0.5 * w * float(t_tap_min_s)
    jitter = 1.645 * w * math.hypot(float(sigma_t_s), float(sigma_sys_s))
    return round(max(2.8, min(5.0, max(min_tap, jitter))), 2)


def compute_effective_acquire_deg(
    omega_dps: float,
    *,
    wedge_half_width_deg: float = 0.0,
    distance_m: float = 0.0,
    tight_target: bool = False,
) -> float:
    """Widen acquire lock gently inside open corridors while keeping close/tight targets crisp."""
    base = compute_controllable_acquire_deg(omega_dps)
    if tight_target or float(distance_m) < 4.5 or float(wedge_half_width_deg) < 6.0:
        return base
    return round(min(6.0, max(base, float(wedge_half_width_deg) * 0.38)), 2)


def compute_vernier_pan(
    az_deg: float,
    *,
    theta_p_deg: float = VERNIER_THETA_P_DEG,
    rear_turn_sign: int = 0,
) -> float:
    """Map geometric error ``az_deg`` into smooth stereo pan ``[-1.0, +1.0]`` with zero front sign flips."""
    az = _wrap_deg(az_deg)
    a = abs(az)
    if a < 0.25:
        return 0.0
    if a >= 150.0 and rear_turn_sign in (-1, 1):
        sign = float(rear_turn_sign)
    else:
        sign = 1.0 if az > 0.0 else -1.0
    return round(sign * math.tanh(a / max(1.0, float(theta_p_deg))), 4)


def compute_vernier_pitch_ratio(abs_az_deg: float) -> float:
    """Strictly monotonic pitch ratio rising toward 1.0 (tonic G4) as ``|az| -> 0`` across 0..180 deg."""
    a = max(0.0, min(180.0, abs(float(abs_az_deg))))
    return round(2.0 ** (-(8.0 / 12.0) * ((a / 180.0) ** 0.72)), 5)


def compute_walk_hold_tick_interval_s(distance_m: float) -> float:
    """Return Choice 1A quiet central assurance tick period (1.00..1.20 s, gently distance-scaled)."""
    d = max(3.0, min(30.0, float(distance_m)))
    u = (d - 3.0) / 27.0
    return round(VERNIER_WALK_TICK_MIN_S + u * (VERNIER_WALK_TICK_MAX_S - VERNIER_WALK_TICK_MIN_S), 3)


def compute_ols_yaw_rate_dps(
    yaw_history: Sequence[tuple[float, float]],
    *,
    max_window_s: float = 0.26,
    min_samples: int = 3,
) -> float | None:
    """Compute sign-pure 4-tick OLS camera yaw angular velocity (deg/s) over recent samples."""
    if not yaw_history:
        return None
    t_last = float(yaw_history[-1][0])
    recent = [(float(t), float(y)) for t, y in yaw_history[-6:] if (t_last - float(t)) <= max_window_s]
    if len(recent) > 4:
        recent = recent[-4:]
    if len(recent) < min_samples:
        return None
    span = recent[-1][0] - recent[0][0]
    if span < 0.025:
        return None

    unwrapped: list[float] = [recent[0][1]]
    step_signs: list[int] = []
    for i in range(1, len(recent)):
        dy = _wrap_deg(recent[i][1] - recent[i - 1][1])
        unwrapped.append(unwrapped[-1] + dy)
        if abs(dy) >= 0.15:
            step_signs.append(1 if dy > 0.0 else -1)
    if not step_signs or (1 in step_signs and -1 in step_signs):
        return None

    n = len(recent)
    t_bar = sum(p[0] for p in recent) / n
    y_bar = sum(unwrapped) / n
    denom = sum((recent[i][0] - t_bar) ** 2 for i in range(n))
    if denom <= 1e-8:
        return None
    num = sum((recent[i][0] - t_bar) * (unwrapped[i] - y_bar) for i in range(n))
    return round(num / denom, 2)


def compute_tzero_react_s(
    abs_omega_dps: float,
    *,
    base_react_s: float = 0.24,
    fast_react_s: float = 0.36,
) -> float:
    """Adapt key-release lead across ED keyboard acceleration ramp (50..85+ deg/s)."""
    w = max(0.0, float(abs_omega_dps))
    if w <= 50.0:
        return float(base_react_s)
    if w >= 85.0:
        return float(fast_react_s)
    frac = (w - 50.0) / 35.0
    return round(float(base_react_s) + frac * (float(fast_react_s) - float(base_react_s)), 4)


def evaluate_tzero_release(
    az_deg: float,
    cam_yaw_dps: float | None,
    *,
    armed: bool = True,
    t_react_s: float | None = None,
    min_omega_dps: float = 18.0,
) -> bool:
    """Return True when closing at ``cam_yaw_dps`` reaches center within ``t_react_s`` (no pan flip)."""
    if not armed or cam_yaw_dps is None or not math.isfinite(cam_yaw_dps):
        return False
    az = _wrap_deg(az_deg)
    omega = float(cam_yaw_dps)
    if abs(omega) < min_omega_dps or abs(az) < 1.5:
        return False
    if (az * omega) <= 0.0:
        return False
    eff_react = float(t_react_s) if t_react_s is not None else compute_tzero_react_s(abs(omega))
    t_zero = abs(az) / abs(omega)
    return t_zero <= eff_react


def synth_vernier_loop_wav(
    freq_hz: float = VERNIER_TONIC_HZ,
    *,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
    """Synthesize a click-free integer-cycle warm harmonic loop centered at ``freq_hz`` (G4)."""
    n_cycles = max(1, int(round(float(freq_hz) * _VERNIER_LOOP_SECONDS)))
    n_samples = max(1, int(round(sample_rate * n_cycles / float(freq_hz))))
    two_pi_cycles = 2.0 * math.pi * n_cycles
    inv_n = 1.0 / n_samples
    samples = [0.0] * n_samples
    for j in range(n_samples):
        phase = two_pi_cycles * j * inv_n
        v = 0.0
        for mult, weight in _VERNIER_HARMONICS:
            v += weight * math.sin(phase * mult)
        samples[j] = v
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.55)


def synth_lock_confirm_wav(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a gentle ascending 2-tone center-lock confirmation (G4 -> D5)."""
    samples = [0.0] * int(round(sample_rate * 0.17))
    d5 = VERNIER_TONIC_HZ * (2.0 ** (7.0 / 12.0))
    harm = ((1.0, 0.85, 0.0), (2.0, 0.12, 16.0))
    _mix_tone_pulse(samples, sample_rate, 0.0, 0.085, VERNIER_TONIC_HZ, 16.0, 0.006, 0.025, harm, 0.85)
    _mix_tone_pulse(samples, sample_rate, 0.055, 0.115, d5, 14.0, 0.006, 0.035, harm, 1.0)
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.54)


def synth_walk_hold_tick_wav(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a very quiet 0.055 s central walk-hold assurance tick (Choice 1A)."""
    samples = [0.0] * int(round(sample_rate * 0.055))
    harm = ((1.0, 0.90, 0.0), (2.0, 0.08, 22.0))
    _mix_tone_pulse(samples, sample_rate, 0.0, 0.055, VERNIER_TONIC_HZ, 26.0, 0.004, 0.020, harm, 1.0)
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.26)


def synth_wall_ahead_thud_wav(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a non-directional low-frequency 130 Hz muffled wall-ahead warning."""
    samples = [0.0] * int(round(sample_rate * 0.12))
    harm = ((1.0, 0.88, 0.0), (1.5, 0.12, 24.0))
    _mix_tone_pulse(samples, sample_rate, 0.0, 0.12, 130.0, 20.0, 0.006, 0.035, harm, 1.0)
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.52)


def synth_slowdown_cue_wav(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a gentle descending 2-tone pre-corner / approach slowdown cue (D5 -> A4)."""
    samples = [0.0] * int(round(sample_rate * 0.18))
    harm = ((1.0, 0.86, 0.0), (2.0, 0.11, 18.0))
    _mix_tone_pulse(samples, sample_rate, 0.0, 0.085, 587.33, 15.0, 0.006, 0.025, harm, 0.90)
    _mix_tone_pulse(samples, sample_rate, 0.065, 0.115, 440.0, 14.0, 0.006, 0.035, harm, 1.0)
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.50)


class SynthizerVernierBackend(SynthizerChimeBackend):
    """Extends ``SynthizerChimeBackend`` with a persistent zero-click 60 Hz continuous stereo loop."""

    def __init__(
        self,
        *,
        chime_wav: bytes,
        aligned_wav: bytes,
        arrival_wav: bytes,
        waypoint_wav: bytes | None = None,
        release_wav: bytes | None = None,
        double_wav: bytes | None = None,
        vernier_wav: bytes | None = None,
        lock_confirm_wav: bytes | None = None,
        walk_tick_wav: bytes | None = None,
        wall_thud_wav: bytes | None = None,
        slowdown_wav: bytes | None = None,
    ) -> None:
        super().__init__(
            chime_wav=chime_wav,
            aligned_wav=aligned_wav,
            arrival_wav=arrival_wav,
            waypoint_wav=waypoint_wav,
            release_wav=release_wav,
            double_wav=double_wav,
        )
        self._vernier_buf = self._lock_confirm_buf = self._walk_tick_buf = self._wall_thud_buf = None
        self._slowdown_buf = None
        self._vernier_src: Any = None
        self._vernier_gen: Any = None
        self._vernier_gain: float = 0.0
        self._vernier_last_update_t: float = 0.0
        try:
            if vernier_wav:
                self._vernier_buf = self._sy.Buffer.from_encoded_data(vernier_wav)
                src = self._sy.ScalarPannedSource(self._ctx, self._sy.PannerStrategy.STEREO)
                src.panning_scalar.value = 0.0
                src.gain.value = 0.0
                gen = self._sy.BufferGenerator(self._ctx)
                gen.buffer.value = self._vernier_buf
                gen.looping.value = True
                gen.pitch_bend.value = 1.0
                src.add_generator(gen)
                self._vernier_src = src
                self._vernier_gen = gen
            if lock_confirm_wav:
                self._lock_confirm_buf = self._sy.Buffer.from_encoded_data(lock_confirm_wav)
            if walk_tick_wav:
                self._walk_tick_buf = self._sy.Buffer.from_encoded_data(walk_tick_wav)
            if wall_thud_wav:
                self._wall_thud_buf = self._sy.Buffer.from_encoded_data(wall_thud_wav)
            if slowdown_wav:
                self._slowdown_buf = self._sy.Buffer.from_encoded_data(slowdown_wav)
        except Exception:
            self.close()
            raise

    def update_vernier(
        self,
        *,
        pan: float,
        pitch_ratio: float,
        gain: float,
        tremolo_hz: float = 0.0,
        active: bool = True,
        now: float | None = None,
    ) -> None:
        t_now = time.monotonic() if now is None else float(now)
        with self._voice_lock:
            if self._closed or self._vernier_src is None or self._vernier_gen is None:
                return
            dt = max(0.004, min(0.05, t_now - self._vernier_last_update_t)) if self._vernier_last_update_t > 0.0 else 0.016
            self._vernier_last_update_t = t_now
            target_gain = max(0.0, min(1.0, float(gain))) if active else 0.0
            if active and float(tremolo_hz) > 0.0:
                lfo = 0.725 + 0.275 * math.cos(2.0 * math.pi * float(tremolo_hz) * t_now)
                target_gain *= lfo
            alpha = min(1.0, dt / max(0.02, VERNIER_LOCK_FADE_S))
            cur = self._vernier_gain + (target_gain - self._vernier_gain) * alpha
            if not active and cur < 0.004:
                cur = 0.0
            self._vernier_gain = cur
            self._vernier_src.gain.value = cur
            self._vernier_src.panning_scalar.value = max(-1.0, min(1.0, float(pan)))
            self._vernier_gen.pitch_bend.value = max(0.5, min(2.0, float(pitch_ratio)))

    def play_lock_confirm(self) -> None:
        if self._lock_confirm_buf is not None:
            self._fire(self._lock_confirm_buf, None, 0.56, 1.0, 0.26, pan=0.0)

    def play_walk_hold_tick(self, gain: float = 0.22) -> None:
        if self._walk_tick_buf is not None:
            self._fire(self._walk_tick_buf, None, max(0.08, min(0.38, float(gain))), 1.0, 0.14, pan=0.0)

    def play_wall_ahead(self) -> None:
        if self._wall_thud_buf is not None:
            self._fire(self._wall_thud_buf, None, 0.52, 1.0, 0.20, pan=0.0)

    def play_slowdown(self) -> None:
        if self._slowdown_buf is not None:
            self._fire(self._slowdown_buf, None, 0.50, 1.0, 0.24, pan=0.0)

    def stop_directional(self) -> None:
        with self._voice_lock:
            self._vernier_gain = 0.0
            if self._vernier_src is not None:
                try:
                    self._vernier_src.gain.value = 0.0
                except Exception:
                    pass
        super().stop_directional()

    def close(self) -> None:
        with self._voice_lock:
            if self._vernier_src is not None and self._vernier_gen is not None:
                self._dispose_voice(self._vernier_src, self._vernier_gen)
            self._vernier_src = None
            self._vernier_gen = None
            self._vernier_gain = 0.0
            for obj in (
                self._vernier_buf,
                self._lock_confirm_buf,
                self._walk_tick_buf,
                self._wall_thud_buf,
                self._slowdown_buf,
            ):
                if obj is not None:
                    try:
                        obj.dec_ref()
                    except Exception:
                        pass
            self._vernier_buf = self._lock_confirm_buf = self._walk_tick_buf = self._wall_thud_buf = None
            self._slowdown_buf = None
        super().close()


def default_vernier_backend_factory() -> SynthizerVernierBackend:
    return SynthizerVernierBackend(
        chime_wav=synth_clear_chime_wav(BASE_A_HZ),
        aligned_wav=synth_aligned_two_tone_wav(),
        arrival_wav=synth_arrival_cue_wav(),
        waypoint_wav=synth_waypoint_cue_wav(),
        release_wav=synth_release_cue_wav(),
        double_wav=synth_double_ping_wav(BASE_A_HZ),
        vernier_wav=synth_vernier_loop_wav(VERNIER_TONIC_HZ),
        lock_confirm_wav=synth_lock_confirm_wav(),
        walk_tick_wav=synth_walk_hold_tick_wav(),
        wall_thud_wav=synth_wall_ahead_thud_wav(),
        slowdown_wav=synth_slowdown_cue_wav(),
    )
