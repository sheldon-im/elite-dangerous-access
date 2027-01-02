"""Pure math and PCM16 WAV synthesis helpers for the 3D spatial compass beacon."""
from __future__ import annotations

import io
import math
import struct
import wave

from ._beacon_math import semitone_pitch_bend


SAMPLE_RATE = 44100
DEFAULT_BASE_HZ = 155
DEFAULT_UPPER_AIR = 0.012


def _enhance_near_center_vector(vec: tuple[float, float, float], in_front: bool) -> tuple[float, float, float]:
    """Gently magnify small front-hemisphere angles so 8-15 deg off-center is unmistakable."""
    vx, vy, vz = vec
    if not in_front:
        return (vx, vy, vz)
    lat = math.hypot(vx, vz)
    if lat < 1e-4:
        return (0.0, 1.0, 0.0)
    ang = math.acos(max(-1.0, min(1.0, vy)))  # 0 .. pi/2
    norm = min(1.0, ang / (math.pi * 0.5))
    boosted_ang = (norm ** 0.72) * (math.pi * 0.5)
    scale = math.sin(boosted_ang) / lat
    return (vx * scale, math.cos(boosted_ang), vz * scale)


def _elevation_pitch_bend(el_deg: float) -> float:
    """Perceptually symmetric logarithmic pitch curve (+-6 semitones over +-90 deg)."""
    return semitone_pitch_bend(
        el_deg,
        max_deg=90.0,
        max_semitones=6.0,
        exponent=0.72,
        deadzone_deg=0.5,
        min_bend=0.68,
        max_bend=1.42,
    )


def _encode_wav_mono(samples: list[float], *, sample_rate: int = SAMPLE_RATE, peak_target: float = 0.78) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        peak = max((abs(s) for s in samples), default=1.0) or 1.0
        scale = peak_target / peak
        pcm = bytearray(len(samples) * 2)
        pack_into = struct.pack_into
        for idx, s in enumerate(samples):
            v = max(-1.0, min(1.0, s * scale))
            pack_into('<h', pcm, idx * 2, int(v * 32767))
        wf.writeframes(bytes(pcm))
    return bytes(buf.getvalue())


def synth_thick_solid_tone(
    base_hz: int = DEFAULT_BASE_HZ,
    *,
    upper_air: float = DEFAULT_UPPER_AIR,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
    """Synthesize a seamless 1.0s exact-period thick, rounded harmonic solid tone (A-option)."""
    n = sample_rate  # 1.0s exact -> every integer frequency completes whole cycles (zero loop seam).
    two_pi = 2.0 * math.pi
    harmonics = (
        (1, 0.70),
        (2, 0.42),
        (3, 0.22),
        (4, 0.11),
        (5, 0.055),
        (6, 0.032),
        (8, upper_air * 1.4),
        (11, upper_air * 1.0),
        (15, upper_air * 0.65),
        (20, upper_air * 0.40),
    )
    samples = [0.0] * n
    f_det1 = base_hz + 1
    f_det2 = base_hz * 2 - 1
    for i in range(n):
        t = i / sample_rate
        v = 0.22 * math.sin(two_pi * f_det1 * t) + 0.14 * math.sin(two_pi * f_det2 * t)
        for mult, amp in harmonics:
            v += amp * math.sin(two_pi * (base_hz * mult) * t)
        samples[i] = v
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.72)


def synth_ascending_two_tone(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a gentle, low-fatigue warm harmonic alignment chime (G4 -> D5).

    Distinct from the 262 Hz docking triad and 330 Hz horizon beacon, using
    raised-cosine soft attack/release and rapidly damped upper partials so
    repeated target locks never cause listening fatigue.
    """
    dur = 0.42
    n = int(sample_rate * dur)
    samples = [0.0] * n
    two_pi = 2.0 * math.pi
    notes = ((0.0, 392.00, 0.19), (0.115, 587.33, 0.29))
    for start_t, f0, ndur in notes:
        s0 = int(start_t * sample_rate)
        sn = int(ndur * sample_rate)
        att = max(1, int(0.022 * sample_rate))
        rel = max(1, int(0.095 * sample_rate))
        for j in range(sn):
            idx = s0 + j
            if idx >= n:
                break
            t = j / sample_rate
            env = math.exp(-4.2 * t)
            if j < att:
                env *= 0.5 * (1.0 - math.cos(math.pi * j / att))
            elif j > sn - rel:
                env *= 0.5 * (1.0 - math.cos(math.pi * (sn - j) / rel))
            v = (
                0.86 * math.sin(two_pi * f0 * t)
                + 0.11 * math.exp(-8.0 * t) * math.sin(two_pi * f0 * 2.0 * t)
                + 0.025 * math.exp(-14.0 * t) * math.sin(two_pi * f0 * 3.0 * t)
            )
            samples[idx] += v * env
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.62)


def synth_dss_entry_pip(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a crisp, soft ~85 ms B4 entry pip when DSS aim enters the planet disc."""
    dur = 0.085
    n = max(1, int(sample_rate * dur))
    f0 = 493.88  # B4 — distinct from G4->D5 lock chime and 220 Hz aim tone.
    two_pi = 2.0 * math.pi
    att = max(1, int(0.012 * sample_rate))
    rel = max(1, int(0.035 * sample_rate))
    samples = [0.0] * n
    for j in range(n):
        t = j / sample_rate
        env = math.exp(-18.0 * t)
        if j < att:
            env *= 0.5 * (1.0 - math.cos(math.pi * j / att))
        elif j > n - rel:
            env *= 0.5 * (1.0 - math.cos(math.pi * (n - j) / rel))
        v = 0.85 * math.sin(two_pi * f0 * t) + 0.15 * math.sin(two_pi * (f0 * 2.0) * t)
        samples[j] = v * env
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.52)


def synth_dss_ring_tone(
    *,
    base_hz: float = 175.0,
    pulse_hz: float = 7.0,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
    """Synthesize a seamless 1.0s pulsed tone indicating the DSS reticle is over a ring."""
    n = max(1, sample_rate)
    two_pi = math.tau
    samples = [
        (
            0.70 * math.sin(two_pi * base_hz * (i / sample_rate))
            + 0.22 * math.sin(two_pi * (base_hz * 2.0) * (i / sample_rate))
            + 0.08 * math.sin(two_pi * (base_hz * 3.0) * (i / sample_rate))
        )
        * (0.55 + 0.45 * math.sin(two_pi * pulse_hz * (i / sample_rate)))
        for i in range(n)
    ]
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.62)
