"""Shared, zero-dependency audio smoothing, SLERP, pitch, and roll-pan math helpers.

Used by both SpatialCompassBeacon (3D HRTF) and HorizonAudioBeacon (stereo artificial horizon)
so smoothing cadence, antipodal rotation, semitone pitch perception, and inverted-roll hysteresis
share one exact mathematical foundation.
"""
from __future__ import annotations

import math

DEFAULT_AUDIO_TICK_S = 1.0 / 60.0
MIN_AUDIO_DT_S = 0.001
MAX_AUDIO_DT_S = 0.10
INVERTED_PAN_LOCK_DEG = 172.0
INVERTED_PAN_RELEASE_DEG = 165.0

_FALLBACK_UNIT_VEC: tuple[float, float, float] = (0.0, 1.0, 0.0)


def _is_finite_real(val: object) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))


def _normalize_unit_vec(vec: tuple[float, float, float]) -> tuple[float, float, float]:
    vx, vy, vz = float(vec[0]), float(vec[1]), float(vec[2])
    if not (math.isfinite(vx) and math.isfinite(vy) and math.isfinite(vz)):
        return _FALLBACK_UNIT_VEC
    mag = math.sqrt(vx * vx + vy * vy + vz * vz)
    if not math.isfinite(mag) or mag < 1e-6:
        return _FALLBACK_UNIT_VEC
    return (vx / mag, vy / mag, vz / mag)


def exp_smoothing_alpha(
    dt_s: float | None,
    tau_s: float,
    *,
    max_alpha: float = 0.98,
) -> float:
    """Return a frame-rate-independent exponential smoothing factor ``1 - exp(-dt / tau)``."""
    dt = float(dt_s) if _is_finite_real(dt_s) else DEFAULT_AUDIO_TICK_S
    dt = max(MIN_AUDIO_DT_S, min(MAX_AUDIO_DT_S, dt))
    if not _is_finite_real(tau_s) or float(tau_s) <= 0.0:
        return max(0.0, min(1.0, float(max_alpha)))
    alpha = 1.0 - math.exp(-dt / float(tau_s))
    return max(0.0, min(float(max_alpha), alpha))


def slerp_unit_vec(
    cur: tuple[float, float, float],
    target: tuple[float, float, float],
    alpha: float,
) -> tuple[float, float, float]:
    """Spherical linear interpolation between two unit 3D vectors with antipodal fallback.

    Preserves exact unit norm even across 180-degree flips so a 3D HRTF emitter never passes
    through ``(0, 0, 0)`` inside the listener's head.
    """
    c = _normalize_unit_vec(cur)
    tgt = _normalize_unit_vec(target)
    t = max(0.0, min(1.0, float(alpha))) if _is_finite_real(alpha) else 0.0
    if t <= 0.0:
        return c
    if t >= 1.0:
        return tgt

    dot = max(-1.0, min(1.0, c[0] * tgt[0] + c[1] * tgt[1] + c[2] * tgt[2]))
    if dot > 0.9995:
        return _normalize_unit_vec((
            c[0] + (tgt[0] - c[0]) * t,
            c[1] + (tgt[1] - c[1]) * t,
            c[2] + (tgt[2] - c[2]) * t,
        ))
    if dot < -0.9995:
        # Antipodal 180 deg flip: pick deterministic orthogonal axis so rotation stays on unit sphere.
        ref = (1.0, 0.0, 0.0) if abs(c[2]) > 0.9 else (0.0, 0.0, 1.0)
        perp = _normalize_unit_vec((
            c[1] * ref[2] - c[2] * ref[1],
            c[2] * ref[0] - c[0] * ref[2],
            c[0] * ref[1] - c[1] * ref[0],
        ))
        theta = math.pi * t
        ct = math.cos(theta)
        st = math.sin(theta)
        return _normalize_unit_vec((
            c[0] * ct + perp[0] * st,
            c[1] * ct + perp[1] * st,
            c[2] * ct + perp[2] * st,
        ))

    theta = math.acos(dot)
    sin_t = math.sin(theta)
    if sin_t < 1e-6:
        return tgt
    w0 = math.sin((1.0 - t) * theta) / sin_t
    w1 = math.sin(t * theta) / sin_t
    return _normalize_unit_vec((
        c[0] * w0 + tgt[0] * w1,
        c[1] * w0 + tgt[1] * w1,
        c[2] * w0 + tgt[2] * w1,
    ))


def semitone_pitch_bend(
    error_deg: float | None,
    *,
    max_deg: float = 90.0,
    max_semitones: float = 6.0,
    exponent: float = 0.72,
    deadzone_deg: float = 0.5,
    min_bend: float = 0.60,
    max_bend: float = 1.55,
) -> float:
    """Map signed angle error to a perceptually symmetric logarithmic semitone pitch multiplier.

    Guarantees ``bend(+d) * bend(-d) == 1.0`` (before clamping) so upward and downward angles
    feel equally expressive to the ear.
    """
    if not _is_finite_real(error_deg):
        return 1.0
    max_d = max(1.0, float(max_deg))
    err = max(-max_d, min(max_d, float(error_deg)))
    if abs(err) < float(deadzone_deg):
        return 1.0
    sign = 1.0 if err > 0.0 else -1.0
    mag = (abs(err) / max_d) ** float(exponent)
    bend = 2.0 ** (sign * mag * (float(max_semitones) / 12.0))
    return max(float(min_bend), min(float(max_bend), bend))


def resolve_inverted_roll_sign(
    roll_deg: float | None,
    prev_sign: float | None,
    *,
    lock_deg: float = INVERTED_PAN_LOCK_DEG,
    release_deg: float = INVERTED_PAN_RELEASE_DEG,
) -> float | None:
    """Latch the shortest recovery pan side near +-180 deg inverted roll to stop L/R flipping."""
    if not _is_finite_real(roll_deg):
        return None
    r = float(roll_deg)
    mag = abs(r)
    if mag <= float(release_deg):
        return None
    if mag >= float(lock_deg):
        if prev_sign in (-1.0, 1.0):
            return float(prev_sign)
        return -1.0 if r >= 0.0 else 1.0
    if prev_sign in (-1.0, 1.0):
        return float(prev_sign)
    return None


def roll_guidance_pan_ramp(
    roll_deg: float | None,
    *,
    level_enter_deg: float = 3.0,
    exponent: float = 0.60,
    committed_inverted_pan_sign: float | None = None,
) -> float:
    """Map ship roll (-180..+180] to a continuous C0 stereo guidance pan (-1.0 left .. +1.0 right).

    Eliminates the step snap at ``level_enter_deg`` while keeping full-strength directional pan
    across the inverted hemisphere (``|roll| >= 90 deg``).
    """
    if not _is_finite_real(roll_deg):
        return 0.0
    r = float(roll_deg)
    mag_deg = abs(r)
    enter = float(level_enter_deg)
    if mag_deg <= enter:
        return 0.0
    direction = -1.0 if r > 0.0 else 1.0
    if mag_deg >= 90.0:
        if committed_inverted_pan_sign in (-1.0, 1.0):
            return float(committed_inverted_pan_sign)
        return direction
    span = max(1.0, 90.0 - enter)
    norm = min(1.0, (mag_deg - enter) / span)
    pan_mag = norm ** float(exponent)
    return max(-1.0, min(1.0, direction * pan_mag))
