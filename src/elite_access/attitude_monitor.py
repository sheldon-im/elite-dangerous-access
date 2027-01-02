"""Real-time bilingual (KO/EN) angle callouts for planetary ship pitch, roll, and heading (yaw).

User-selected UX (2026-11-29 KST — Option 3B):
- Announces exact 15-degree multiple crossings (15, 30, 45, ...) and level (0 deg)
  crossings during continuous pitch/roll/heading motion, rate-limited so fast spins
  never queue stale speech and hysteresis-guarded against boundary chatter.
- Announces the exact settled angle (~0.28s steady) for ONLY the axes that changed.
- Announces inverted-ship entry (|roll| >= 95 deg) immediately even on initial seed,
  and upright recovery when returning below 80 deg.
- Announces combined '완전 수평' / 'Fully level' once when both pitch and roll settle
  within +-3 deg.
"""
from __future__ import annotations

import math
import time
from typing import Any

from .i18n import format_degrees, pick, t

STEP_DEG = 15.0
LEVEL_ENTER_DEG = 3.0
LEVEL_EXIT_DEG = 6.0
INVERTED_ENTER_DEG = 95.0
INVERTED_EXIT_DEG = 80.0
MOTION_THRESHOLD_DEG = 2.0
SETTLE_DELAY_S = 0.28
SETTLE_MIN_DELTA_ATTITUDE_DEG = 3.0
SETTLE_MIN_DELTA_HEADING_DEG = 4.0
STEP_COOLDOWN_S = 0.35
HEADING_GIMBAL_LOCK_PITCH_DEG = 75.0

ATTITUDE_PRIORITY = 45
INVERTED_PRIORITY = 65


def _circular_delta_deg(new_deg: float, old_deg: float) -> float:
    """Signed shortest angular difference (new - old) in (-180, +180]."""
    d = ((float(new_deg) - float(old_deg) + 180.0) % 360.0) - 180.0
    return 180.0 if d <= -180.0 else d


def _fmt_pitch_deg(deg: float, *, is_level: bool = False) -> str:
    """Format pitch as a horizon-relative nose reading (distinct from steering instructions)."""
    if is_level or abs(deg) <= LEVEL_ENTER_DEG:
        return pick('기수 수평', 'Nose level')
    val = max(1, int(round(abs(deg))))
    deg_s = format_degrees(val)
    if deg > 0.0:
        return t('기수 수평 위 {deg}', 'Nose {deg} above horizon', deg=deg_s)
    return t('기수 수평 아래 {deg}', 'Nose {deg} below horizon', deg=deg_s)


def _fmt_roll_deg(deg: float, *, is_level: bool = False) -> str:
    """Format roll angle aligned with 1A guidance panning (turn toward the spoken side to level).

    Positive roll_deg (banked right) -> roll LEFT (',') -> '롤 왼쪽으로 N도' / 'Roll left N degrees'
    Negative roll_deg (banked left)  -> roll RIGHT ('.') -> '롤 오른쪽으로 N도' / 'Roll right N degrees'
    """
    if is_level or abs(deg) <= LEVEL_ENTER_DEG:
        return pick('롤 수평', 'Roll level')
    val = max(1, int(round(abs(deg))))
    deg_s = format_degrees(val)
    side = pick('왼쪽으로', 'left') if deg > 0.0 else pick('오른쪽으로', 'right')
    if abs(deg) > 90.0:
        return t('뒤집힘, {side} {deg}', 'Inverted, roll {side} {deg}', side=side, deg=deg_s)
    return t('롤 {side} {deg}', 'Roll {side} {deg}', side=side, deg=deg_s)


def _fmt_heading_deg(deg: float) -> str:
    h = int(round(deg)) % 360
    cardinal = {
        0: pick(' 북쪽', ' North'),
        90: pick(' 동쪽', ' East'),
        180: pick(' 남쪽', ' South'),
        270: pick(' 서쪽', ' West'),
    }.get(h, '')
    return t('방위 {deg}{cardinal}', 'Heading {deg}{cardinal}', deg=format_degrees(h), cardinal=cardinal)


def _crossed_step_linear(old_val: float, new_val: float, step: float) -> float | None:
    """Return the latest exact multiple of ``step`` crossed between ``old_val`` and ``new_val``."""
    if abs(new_val - old_val) < 1e-6:
        return None
    if new_val > old_val:
        k_high = int(math.floor(new_val / step))
        k_low = int(math.floor(old_val / step))
        if k_high > k_low:
            return k_high * step
    else:
        k_low = int(math.ceil(new_val / step))
        k_high = int(math.ceil(old_val / step))
        if k_low < k_high:
            return k_low * step
    return None


def _crossed_step_circular(old_deg: float, new_deg: float, step: float) -> float | None:
    """Return the latest exact multiple of ``step`` crossed along shortest circular arc."""
    delta = _circular_delta_deg(new_deg, old_deg)
    crossed = _crossed_step_linear(old_deg, old_deg + delta, step)
    if crossed is None:
        return None
    return crossed % 360.0


class AttitudeSpeechMonitor:
    """Pure deterministic state machine emitting concise KO/EN pitch/roll/heading callouts."""

    def __init__(
        self,
        *,
        step_deg: float = STEP_DEG,
        settle_delay_s: float = SETTLE_DELAY_S,
        step_cooldown_s: float = STEP_COOLDOWN_S,
    ) -> None:
        self._step_deg = max(5.0, float(step_deg))
        self._settle_delay_s = max(0.05, float(settle_delay_s))
        self._step_cooldown_s = max(0.05, float(step_cooldown_s))
        self.reset()

    def reset(self) -> None:
        self._seeded = False
        self._last_pitch: float | None = None
        self._last_roll: float | None = None
        self._last_heading: float | None = None

        self._anchor_pitch: float | None = None
        self._anchor_roll: float | None = None
        self._anchor_heading: float | None = None

        self._spoken_pitch: float | None = None
        self._spoken_roll: float | None = None
        self._spoken_heading: float | None = None

        self._last_pitch_step: float | None = None
        self._last_roll_step: float | None = None
        self._last_heading_step: float | None = None

        self._pitch_level = False
        self._roll_level = False
        self._full_level_announced = False
        self._inverted = False

        self._pitch_moving = False
        self._roll_moving = False
        self._heading_moving = False
        self._pitch_last_move: float = 0.0
        self._roll_last_move: float = 0.0
        self._heading_last_move: float = 0.0
        self._last_step_speak: float = -999.0

    def update(
        self,
        snapshot: Any | None,
        *,
        docked: bool = False,
        landed: bool = False,
        verbosity: str = 'normal',
        now_mono: float | None = None,
    ) -> list[tuple[str, int, str]]:
        """Process one OrbitalHudSnapshot; return ``[(text, priority, key), ...]``."""
        if docked or landed or snapshot is None or not getattr(snapshot, 'active', False):
            self.reset()
            return []

        pitch = getattr(snapshot, 'pitch_deg', None)
        roll = getattr(snapshot, 'roll_deg', None)
        heading = getattr(snapshot, 'heading_deg', None)
        if pitch is None and roll is None and heading is None:
            return []

        now = time.monotonic() if now_mono is None else float(now_mono)
        pitch_f = float(pitch) if pitch is not None and math.isfinite(pitch) else None
        roll_f = float(roll) if roll is not None and math.isfinite(roll) else None
        hdg_f = (float(heading) % 360.0) if heading is not None and math.isfinite(heading) else None

        # First active sample: seed silently (except immediate inverted-ship safety alert).
        if not self._seeded:
            self._seeded = True
            self._last_pitch = self._anchor_pitch = self._spoken_pitch = pitch_f
            self._last_roll = self._anchor_roll = self._spoken_roll = roll_f
            self._last_heading = self._anchor_heading = self._spoken_heading = hdg_f
            self._pitch_level = bool(pitch_f is not None and abs(pitch_f) <= LEVEL_ENTER_DEG)
            self._roll_level = bool(roll_f is not None and abs(roll_f) <= LEVEL_ENTER_DEG)
            self._full_level_announced = bool(self._pitch_level and self._roll_level)
            if roll_f is not None and abs(roll_f) >= INVERTED_ENTER_DEG:
                self._inverted = True
                side = pick('왼쪽으로', 'left') if roll_f > 0.0 else pick('오른쪽으로', 'right')
                deg_s = format_degrees(int(round(abs(roll_f))))
                parts = [t('기체 뒤집힘, {side} 롤 {deg}', 'Ship inverted, roll {side} {deg}', side=side, deg=deg_s)]
                if pitch_f is not None:
                    parts.append(_fmt_pitch_deg(pitch_f, is_level=self._pitch_level))
                return [(', '.join(parts), INVERTED_PRIORITY, 'attitude:inverted')]
            return []

        prev_pitch = self._last_pitch
        prev_roll = self._last_roll
        prev_hdg = self._last_heading
        self._last_pitch = pitch_f
        self._last_roll = roll_f
        self._last_heading = hdg_f

        alerts: list[tuple[str, int, str]] = []

        # 1. Track per-axis motion against motion anchor
        if pitch_f is not None:
            if self._anchor_pitch is None or abs(pitch_f - self._anchor_pitch) >= MOTION_THRESHOLD_DEG:
                self._pitch_moving = True
                self._pitch_last_move = now
                self._anchor_pitch = pitch_f

        if roll_f is not None:
            if self._anchor_roll is None or abs(_circular_delta_deg(roll_f, self._anchor_roll)) >= MOTION_THRESHOLD_DEG:
                self._roll_moving = True
                self._roll_last_move = now
                self._anchor_roll = roll_f

        heading_gimbal_locked = bool(pitch_f is not None and abs(pitch_f) >= HEADING_GIMBAL_LOCK_PITCH_DEG)
        if hdg_f is not None:
            if heading_gimbal_locked:
                # Suppress gimbal-pole heading noise during steep climbs/dives without losing sync.
                self._heading_moving = False
                self._anchor_heading = hdg_f
                self._spoken_heading = hdg_f
                self._last_heading_step = None
            elif self._anchor_heading is None or abs(_circular_delta_deg(hdg_f, self._anchor_heading)) >= MOTION_THRESHOLD_DEG:
                self._heading_moving = True
                self._heading_last_move = now
                self._anchor_heading = hdg_f

        # 2. Inverted transition (highest safety priority; active even in quiet verbosity)
        if roll_f is not None:
            if not self._inverted and abs(roll_f) >= INVERTED_ENTER_DEG:
                self._inverted = True
                self._spoken_roll = roll_f
                self._last_roll_step = None
                self._full_level_announced = False
                side = pick('왼쪽으로', 'left') if roll_f > 0.0 else pick('오른쪽으로', 'right')
                deg_s = format_degrees(int(round(abs(roll_f))))
                alerts.append((
                    t('기체 뒤집힘, {side} 롤 {deg}', 'Ship inverted, roll {side} {deg}', side=side, deg=deg_s),
                    INVERTED_PRIORITY,
                    'attitude:inverted',
                ))
            elif self._inverted and abs(roll_f) <= INVERTED_EXIT_DEG:
                self._inverted = False
                self._spoken_roll = roll_f
                self._last_roll_step = None
                self._roll_level = abs(roll_f) <= LEVEL_ENTER_DEG
                alerts.append((
                    t(
                        '정자세 복귀, {roll}',
                        'Upright recovered, {roll}',
                        roll=_fmt_roll_deg(roll_f, is_level=self._roll_level),
                    ),
                    INVERTED_PRIORITY,
                    'attitude:upright',
                ))

        if verbosity == 'quiet':
            return alerts

        # 3. Level state tracking with hysteresis
        pitch_just_leveled = False
        if pitch_f is not None:
            if self._pitch_level and abs(pitch_f) > LEVEL_EXIT_DEG:
                self._pitch_level = False
                self._full_level_announced = False
            elif not self._pitch_level and abs(pitch_f) <= LEVEL_ENTER_DEG:
                self._pitch_level = True
                pitch_just_leveled = True

        roll_just_leveled = False
        if roll_f is not None:
            if self._roll_level and abs(roll_f) > LEVEL_EXIT_DEG:
                self._roll_level = False
                self._full_level_announced = False
            elif not self._roll_level and abs(roll_f) <= LEVEL_ENTER_DEG:
                self._roll_level = True
                roll_just_leveled = True

        # Combined full-level celebration (once per tilt cycle)
        if (pitch_f is not None and roll_f is not None
                and self._pitch_level and self._roll_level
                and not self._full_level_announced
                and (pitch_just_leveled or roll_just_leveled)):
            self._full_level_announced = True
            self._spoken_pitch = pitch_f
            self._spoken_roll = roll_f
            self._last_pitch_step = 0.0
            self._last_roll_step = 0.0
            self._pitch_moving = False
            self._roll_moving = False
            self._last_step_speak = now
            alerts.append((pick('완전 수평', 'Fully level'), ATTITUDE_PRIORITY + 2, 'attitude:level'))
            return alerts

        # 4. Active 15-degree exact crossings (Option 3B) & single-axis level crossing
        step_parts: list[str] = []
        can_step = (now - self._last_step_speak) >= self._step_cooldown_s

        if pitch_f is not None:
            if pitch_just_leveled:
                step_parts.append(pick('기수 수평', 'Nose level'))
                self._spoken_pitch = pitch_f
                self._last_pitch_step = 0.0
            elif self._pitch_moving and can_step and prev_pitch is not None:
                crossed = _crossed_step_linear(prev_pitch, pitch_f, self._step_deg)
                if crossed is not None and abs(crossed) > 1e-6 and crossed != self._last_pitch_step:
                    clamped = max(-90.0, min(90.0, crossed))
                    step_parts.append(_fmt_pitch_deg(clamped))
                    self._spoken_pitch = clamped
                    self._last_pitch_step = clamped

        if roll_f is not None and not alerts:
            if roll_just_leveled:
                step_parts.append(pick('롤 수평', 'Roll level'))
                self._spoken_roll = roll_f
                self._last_roll_step = 0.0
            elif self._roll_moving and can_step and prev_roll is not None:
                delta_r = _circular_delta_deg(roll_f, prev_roll)
                crossed = _crossed_step_linear(prev_roll, prev_roll + delta_r, self._step_deg)
                if crossed is not None:
                    # Wrap back to (-180, 180]
                    c_norm = ((crossed + 180.0) % 360.0) - 180.0
                    if c_norm <= -180.0:
                        c_norm = 180.0
                    if abs(c_norm) > 1e-6 and c_norm != self._last_roll_step:
                        step_parts.append(_fmt_roll_deg(c_norm))
                        self._spoken_roll = c_norm
                        self._last_roll_step = c_norm

        if hdg_f is not None and not heading_gimbal_locked:
            if self._heading_moving and can_step and prev_hdg is not None:
                crossed = _crossed_step_circular(prev_hdg, hdg_f, self._step_deg)
                if crossed is not None and crossed != self._last_heading_step:
                    step_parts.append(_fmt_heading_deg(crossed))
                    self._spoken_heading = crossed
                    self._last_heading_step = crossed

        if step_parts:
            self._last_step_speak = now
            alerts.append((', '.join(step_parts), ATTITUDE_PRIORITY, 'attitude:step'))
            return alerts

        # 5. Settled exact-angle readout (~0.28s after stopping movement) for changed axes only
        settle_parts: list[str] = []

        if pitch_f is not None and self._pitch_moving and (now - self._pitch_last_move) >= self._settle_delay_s:
            self._pitch_moving = False
            if self._spoken_pitch is None or abs(pitch_f - self._spoken_pitch) >= SETTLE_MIN_DELTA_ATTITUDE_DEG:
                settle_parts.append(_fmt_pitch_deg(pitch_f, is_level=self._pitch_level))
                self._spoken_pitch = pitch_f
                self._last_pitch_step = None

        if roll_f is not None and self._roll_moving and (now - self._roll_last_move) >= self._settle_delay_s:
            self._roll_moving = False
            if (self._spoken_roll is None
                    or abs(_circular_delta_deg(roll_f, self._spoken_roll)) >= SETTLE_MIN_DELTA_ATTITUDE_DEG):
                settle_parts.append(_fmt_roll_deg(roll_f, is_level=self._roll_level))
                self._spoken_roll = roll_f
                self._last_roll_step = None

        if hdg_f is not None and not heading_gimbal_locked and self._heading_moving and (now - self._heading_last_move) >= self._settle_delay_s:
            self._heading_moving = False
            if (self._spoken_heading is None
                    or abs(_circular_delta_deg(hdg_f, self._spoken_heading)) >= SETTLE_MIN_DELTA_HEADING_DEG):
                settle_parts.append(_fmt_heading_deg(hdg_f))
                self._spoken_heading = hdg_f
                self._last_heading_step = None

        if settle_parts:
            alerts.append((', '.join(settle_parts), ATTITUDE_PRIORITY, 'attitude:settle'))

        return alerts
