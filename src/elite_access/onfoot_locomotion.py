"""Pure read-only Odyssey on-foot posture (standing/crouched) and forward pace tracker.

Derives stance purely from live 3D eye-to-root elevation along the local gravity-up
axis and derives steady-state forward pace purely from player-frame velocity, avoiding
fragile key-toggle guessing across focus changes or OS modifier shortcuts.
"""
from __future__ import annotations

from collections import deque
import math
import time
from typing import Any, Callable

from elite_access.i18n import pick

_EYE_DIST_MAX_M = 2.6
_EYE_HEIGHT_MIN_M = -0.5
_EYE_HEIGHT_MAX_M = 2.4
_UP_MAG_MIN = 0.85
_UP_MAG_MAX = 1.15

_STAND_CALIB_SAMPLES = 3
_STAND_CALIB_SPREAD_M = 0.15
_STAND_UPWARD_DRIFT_MAX_M = 0.25
_AIRBORNE_VERT_SPEED_M_S = 0.85

POSTURE_CROUCH_ENTER_DROP_M = 0.25
POSTURE_STAND_EXIT_DROP_M = 0.12
POSTURE_DWELL_S = 0.14
POSTURE_COOLDOWN_S = 0.60

_GAIT_HISTORY_MAX_S = 0.60
_GAIT_MIN_SPEED_M_S = 0.55
_GAIT_FWD_COS_MIN = 0.70
_GAIT_LAT_RATIO_MAX = 0.45
_GAIT_PLATEAU_MIN_AGE_S = 0.18
_GAIT_PLATEAU_MAX_AGE_S = 0.55
_GAIT_PLATEAU_DELTA_MAX_M_S = 0.45
_GAIT_COOLDOWN_S = 1.00

GAIT_SPRINT_ENTER_M_S = 3.45
GAIT_SPRINT_STAY_M_S = 3.20
GAIT_SPRINT_DWELL_S = 0.35

GAIT_NORMAL_MIN_M_S = 2.15
GAIT_NORMAL_MAX_M_S = 3.15
GAIT_NORMAL_DWELL_S = 0.40

GAIT_SLOW_MIN_M_S = 0.65
GAIT_SLOW_MAX_M_S = 1.85
GAIT_SLOW_DWELL_S = 0.45


def _unit_up_vec(up: Any) -> tuple[float, float, float] | None:
    if up is None or len(up) < 3:
        return None
    ux, uy, uz = float(up[0]), float(up[1]), float(up[2])
    if not (math.isfinite(ux) and math.isfinite(uy) and math.isfinite(uz)):
        return None
    mag = math.sqrt(ux * ux + uy * uy + uz * uz)
    if not (_UP_MAG_MIN <= mag <= _UP_MAG_MAX):
        return None
    return (ux / mag, uy / mag, uz / mag)


def _dot3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def compute_eye_height_m(pose: Any | None) -> float | None:
    """Return signed eye height above player root along local ``up``, or ``None`` if invalid."""
    if pose is None:
        return None
    if getattr(pose, 'pose_yaw_source', '') != 'eye':
        return None
    eye_pos = getattr(pose, 'eye_pos', None)
    world_pos = getattr(pose, 'world_pos', None)
    if eye_pos is None or world_pos is None or len(eye_pos) < 3 or len(world_pos) < 3:
        return None
    u_up = _unit_up_vec(getattr(pose, 'up', None))
    if u_up is None:
        return None
    dx = float(eye_pos[0]) - float(world_pos[0])
    dy = float(eye_pos[1]) - float(world_pos[1])
    dz = float(eye_pos[2]) - float(world_pos[2])
    if not (math.isfinite(dx) and math.isfinite(dy) and math.isfinite(dz)):
        return None
    if math.sqrt(dx * dx + dy * dy + dz * dz) > _EYE_DIST_MAX_M:
        return None
    height = dx * u_up[0] + dy * u_up[1] + dz * u_up[2]
    if not (_EYE_HEIGHT_MIN_M <= height <= _EYE_HEIGHT_MAX_M):
        return None
    return round(height, 4)


class OnFootLocomotionTracker:
    """Tracks crouched/standing posture and steady-state forward walking/sprinting pace."""

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._posture: str = 'standing'
        self._pending_posture: str | None = None
        self._pending_posture_since: float | None = None
        self._last_posture_announce_mono: float = -10.0
        self._calib_samples: deque[float] = deque(maxlen=_STAND_CALIB_SAMPLES)
        self._stand_eye_h: float | None = None
        self._last_eye_h: float | None = None

        self._gait: str = ''
        self._pending_gait: str | None = None
        self._pending_gait_since: float | None = None
        self._last_gait_announce_mono: float = -10.0
        self._speed_history: deque[tuple[float, float]] = deque(maxlen=40)

    @property
    def posture(self) -> str:
        return self._posture

    @property
    def gait(self) -> str:
        return self._gait

    @property
    def last_eye_height_m(self) -> float | None:
        return self._last_eye_h

    def reset(self) -> None:
        self._posture = 'standing'
        self._pending_posture = None
        self._pending_posture_since = None
        self._last_posture_announce_mono = -10.0
        self._calib_samples.clear()
        self._stand_eye_h = None
        self._last_eye_h = None
        self._gait = ''
        self._pending_gait = None
        self._pending_gait_since = None
        self._last_gait_announce_mono = -10.0
        self._speed_history.clear()

    def pause(self) -> None:
        """Clear transient speed/dwell buffers across menu or focus pauses."""
        self._speed_history.clear()
        self._pending_gait = None
        self._pending_gait_since = None
        self._pending_posture = None
        self._pending_posture_since = None

    def _clear_pending_gait(self) -> None:
        self._pending_gait = None
        self._pending_gait_since = None

    def _update_posture(self, pose: Any, now: float, *, lang: str | None = None) -> str:
        eye_h = compute_eye_height_m(pose)
        if eye_h is None:
            self._pending_posture = None
            self._pending_posture_since = None
            return ''
        self._last_eye_h = eye_h

        u_up = _unit_up_vec(getattr(pose, 'up', None))
        vel = getattr(pose, 'velocity', None)
        if u_up is not None and vel is not None and len(vel) >= 3:
            vy = float(vel[0]) * u_up[0] + float(vel[1]) * u_up[1] + float(vel[2]) * u_up[2]
            if math.isfinite(vy) and abs(vy) > _AIRBORNE_VERT_SPEED_M_S:
                self._pending_posture = None
                self._pending_posture_since = None
                return ''

        if self._stand_eye_h is None:
            self._calib_samples.append(eye_h)
            if len(self._calib_samples) >= _STAND_CALIB_SAMPLES:
                span = max(self._calib_samples) - min(self._calib_samples)
                if span <= _STAND_CALIB_SPREAD_M:
                    self._stand_eye_h = max(self._calib_samples)
            return ''

        if self._posture == 'standing' and 0.0 < (eye_h - self._stand_eye_h) <= _STAND_UPWARD_DRIFT_MAX_M:
            self._stand_eye_h = eye_h

        drop = self._stand_eye_h - eye_h
        if self._posture == 'standing':
            desired = 'crouched' if drop >= POSTURE_CROUCH_ENTER_DROP_M else 'standing'
        else:
            desired = 'standing' if drop <= POSTURE_STAND_EXIT_DROP_M else 'crouched'

        if desired == self._posture:
            self._pending_posture = None
            self._pending_posture_since = None
            return ''
        if self._pending_posture != desired:
            self._pending_posture = desired
            self._pending_posture_since = now
            return ''
        if self._pending_posture_since is not None and (now - self._pending_posture_since) >= POSTURE_DWELL_S:
            if (now - self._last_posture_announce_mono) < POSTURE_COOLDOWN_S:
                return ''
            self._posture = desired
            self._pending_posture = None
            self._pending_posture_since = None
            self._last_posture_announce_mono = now
            self._clear_pending_gait()
            if desired == 'crouched':
                return pick('앉기', 'Crouched', lang=lang)
            return pick('서기', 'Standing', lang=lang)
        return ''

    def _classify_steady_gait(self, speed: float) -> tuple[str, float] | None:
        sprint_lo = GAIT_SPRINT_STAY_M_S if self._gait == 'sprint' else GAIT_SPRINT_ENTER_M_S
        if speed >= sprint_lo:
            return 'sprint', GAIT_SPRINT_DWELL_S
        if GAIT_NORMAL_MIN_M_S <= speed <= GAIT_NORMAL_MAX_M_S:
            return 'normal', GAIT_NORMAL_DWELL_S
        if GAIT_SLOW_MIN_M_S <= speed <= GAIT_SLOW_MAX_M_S:
            return 'slow_walk', GAIT_SLOW_DWELL_S
        return None

    def _update_gait(self, pose: Any, now: float, *, lang: str | None = None) -> str:
        if self._posture == 'crouched':
            self._speed_history.clear()
            self._clear_pending_gait()
            return ''

        speed = float(getattr(pose, 'speed_m_s', 0.0) or 0.0)
        if not math.isfinite(speed) or speed < _GAIT_MIN_SPEED_M_S:
            self._speed_history.clear()
            self._clear_pending_gait()
            return ''

        vel = getattr(pose, 'velocity', None)
        fwd = getattr(pose, 'forward', None)
        right = getattr(pose, 'right', None)
        if (
            vel is None or fwd is None or right is None
            or len(vel) < 3 or len(fwd) < 3 or len(right) < 3
        ):
            self._clear_pending_gait()
            return ''
        vel_t = (float(vel[0]), float(vel[1]), float(vel[2]))
        fwd_t = (float(fwd[0]), float(fwd[1]), float(fwd[2]))
        right_t = (float(right[0]), float(right[1]), float(right[2]))
        if not all(math.isfinite(x) for x in (*vel_t, *fwd_t, *right_t)):
            self._clear_pending_gait()
            return ''
        fwd_v = _dot3(vel_t, fwd_t)
        lat_v = abs(_dot3(vel_t, right_t))
        if fwd_v < _GAIT_FWD_COS_MIN * speed or lat_v > _GAIT_LAT_RATIO_MAX * speed:
            self._speed_history.clear()
            self._clear_pending_gait()
            return ''

        while self._speed_history and (now - self._speed_history[0][0]) > _GAIT_HISTORY_MAX_S:
            self._speed_history.popleft()
        self._speed_history.append((now, speed))

        ref_speed: float | None = None
        for ts, sp in reversed(self._speed_history):
            age = now - ts
            if _GAIT_PLATEAU_MIN_AGE_S <= age <= _GAIT_PLATEAU_MAX_AGE_S:
                ref_speed = sp
                break
        if ref_speed is None or abs(speed - ref_speed) > _GAIT_PLATEAU_DELTA_MAX_M_S:
            self._clear_pending_gait()
            return ''

        classified = self._classify_steady_gait(speed)
        if classified is None:
            self._clear_pending_gait()
            return ''
        cand_gait, dwell_s = classified
        if cand_gait == self._gait:
            self._clear_pending_gait()
            return ''
        if self._pending_gait != cand_gait:
            self._pending_gait = cand_gait
            self._pending_gait_since = now
            return ''
        if self._pending_gait_since is None or (now - self._pending_gait_since) < dwell_s:
            return ''

        first_obs = (self._gait == '')
        if first_obs and cand_gait == 'normal':
            self._gait = 'normal'
            self._clear_pending_gait()
            return ''
        if not first_obs and (now - self._last_gait_announce_mono) < _GAIT_COOLDOWN_S:
            return ''
        self._gait = cand_gait
        self._clear_pending_gait()
        self._last_gait_announce_mono = now
        if cand_gait == 'sprint':
            return pick('달리기', 'Sprinting', lang=lang)
        if cand_gait == 'slow_walk':
            return pick('느리게 걷기', 'Slow walk', lang=lang)
        return pick('보통 걷기', 'Normal walk', lang=lang)

    def update(
        self,
        snapshot: Any | None,
        *,
        now: float | None = None,
        lang: str | None = None,
    ) -> tuple[str, ...]:
        """Inspect one live ``HumanoidStateSnapshot`` and return spoken state-change labels."""
        if snapshot is None or not getattr(snapshot, 'on_foot', False):
            self.reset()
            return ()
        pose = getattr(snapshot, 'pose', None)
        if pose is None:
            return ()
        t_now = self._clock() if now is None else float(now)
        msgs: list[str] = []
        p_msg = self._update_posture(pose, t_now, lang=lang)
        if p_msg:
            msgs.append(p_msg)
        g_msg = self._update_gait(pose, t_now, lang=lang)
        if g_msg:
            msgs.append(g_msg)
        return tuple(msgs)

    def format_state_summary(self, *, lang: str | None = None) -> str:
        """Return concise non-default posture/pace labels for orientation queries."""
        parts: list[str] = []
        if self._posture == 'crouched':
            parts.append(pick('앉은 상태', 'crouched', lang=lang))
        if self._gait == 'sprint':
            parts.append(pick('달리기', 'sprinting', lang=lang))
        elif self._gait == 'slow_walk':
            parts.append(pick('느리게 걷기', 'slow walk', lang=lang))
        return ', '.join(parts)
