"""Player-triggered closed-loop 3D reticle snap assist for the Galaxy Map.

When the player selects a star using J/K in ``GalaxyMapNavigator`` and presses
Space while focus is strictly on the 3D map canvas (``map_selection``), this
controller guides Elite Dangerous's own 3D reticle (``GalaxyMapCamera.pivot_pos``)
onto ``star.star_pos`` using the player's verified ``CamTranslate*`` /
``CamZoom*`` bindings until ``hovered_system_address`` matches the target star,
then activates ``UI_Select``.

Safety guarantees:
- Pure read-only RAM feedback (no memory writes, hooks, or DLL injection).
- Uses ``InputGuard`` (via ``key_sender``) so synthetic keys carry
  ``ED_SYNTHETIC_EXTRA_INFO`` and never corrupt human-input tracking.
- Aborts immediately on any human key press, leaving ``GuiFocus == 6``,
  opening the '/' dashboard, entering a text input, or losing window focus.
- Never sends ``UI_Select`` unless ``hovered_system_address`` matches the
  exact requested ``system_address`` (never clicks empty space or a neighbor).
- Self-calibrates horizontal/vertical/zoom speed gains from observed cursor
  displacement and aborts cleanly on stalls, inverted axes, or budget limits.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import math
import threading
import time
from typing import Any

from native.data_flow.models import GalaxyMapCameraView, GalaxyMapStarView

from .i18n import pick

DEFAULT_GALAXY_MAP_KEYS: dict[str, str] = {
    'forward': 'Key_W',
    'backward': 'Key_S',
    'left': 'Key_A',
    'right': 'Key_D',
    'up': 'Key_R',
    'down': 'Key_F',
    'zoom_in': 'Key_Z',
    'zoom_out': 'Key_X',
    'select': 'Key_Space',
}

_GALAXY_MAP_ACTION_MAP: dict[str, str] = {
    'forward': 'CamTranslateForward',
    'backward': 'CamTranslateBackward',
    'left': 'CamTranslateLeft',
    'right': 'CamTranslateRight',
    'up': 'CamTranslateUp',
    'down': 'CamTranslateDown',
    'zoom_in': 'CamZoomIn',
    'zoom_out': 'CamZoomOut',
    'select': 'UI_Select',
}

_INITIAL_HORIZ_GAIN = 0.55  # ly / s / zoom_ly
_INITIAL_VERT_GAIN = 0.45   # ly / s / zoom_ly
_INITIAL_ZOOM_RATE = 0.90   # d(ln zoom) / s
_MIN_HORIZ_SPEED_LY_S = 4.0
_MIN_VERT_SPEED_LY_S = 3.0
_GAIN_MIN = 0.06
_GAIN_MAX = 6.0
_ZOOM_RATE_MIN = 0.15
_ZOOM_RATE_MAX = 4.0
_DAMPING = 0.85

_MAX_ELAPSED_S = 12.0
_MAX_PULSES = 45
_MAX_STALL_STREAK = 5
_MAX_WRONG_DIR_STREAK = 3
_MAX_READ_FAILURES = 6
_MAX_SELECT_ATTEMPTS = 3
_MAX_CLOSE_NO_HOVER = 3
_CLOSE_ERR_LY = 0.12


@dataclass(frozen=True)
class GalaxyMapSnapResult:
    """Outcome emitted when a player-triggered Galaxy Map cursor snap ends."""

    status: str  # 'selected' | 'already_selected' | 'cancelled' | 'failed'
    star_system: str
    system_address: int
    distance_ly: float | None = None
    pulses: int = 0
    reason: str = ''
    silent: bool = False


def resolve_galaxy_map_keys(bindings: dict[str, Any] | None) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Resolve active keyboard bindings for Galaxy Map camera translation, zoom, and UI_Select."""
    resolved: dict[str, tuple[str, tuple[str, ...]]] = {
        role: (key, ()) for role, key in DEFAULT_GALAXY_MAP_KEYS.items()
    }
    if not isinstance(bindings, dict):
        return resolved
    if 'confirmed' in bindings and not bindings.get('confirmed'):
        return resolved
    by_ctx = bindings.get('actions_by_context')
    maps: list[dict[str, Any]] = []
    if isinstance(by_ctx, dict):
        for ctx_name in ('general', 'ship'):
            cmap = by_ctx.get(ctx_name)
            if isinstance(cmap, dict):
                maps.append(cmap)
    top_actions = bindings.get('actions')
    if isinstance(top_actions, dict):
        maps.append(top_actions)

    for role, action_name in _GALAXY_MAP_ACTION_MAP.items():
        found = False
        for amap in maps:
            cands = amap.get(action_name)
            if not isinstance(cands, list):
                continue
            for cand in cands:
                if not isinstance(cand, dict):
                    continue
                dev = cand.get('device')
                key = cand.get('key')
                if dev in (None, 'Keyboard') and isinstance(key, str) and key.strip() and key != '{NoDevice}':
                    mods = tuple(m for m in (cand.get('modifiers') or ()) if isinstance(m, str) and m)
                    resolved[role] = (key.strip(), mods)
                    found = True
                    break
            if found:
                break
    return resolved


def _camera_xz_basis(cam: GalaxyMapCameraView) -> tuple[float, float, float, float]:
    fx, _, fz = cam.forward_xz
    fn = math.hypot(fx, fz)
    if fn < 1e-6:
        yr = math.radians(cam.yaw_deg)
        fx, fz = math.sin(yr), math.cos(yr)
    else:
        fx, fz = fx / fn, fz / fn

    rx, _, rz = cam.right_vec
    rn = math.hypot(rx, rz)
    if rn < 1e-6:
        yr = math.radians(cam.yaw_deg)
        rx, rz = math.cos(yr), -math.sin(yr)
    else:
        rx, rz = rx / rn, rz / rn
    return fx, fz, rx, rz


def project_camera_error(
    cam: GalaxyMapCameraView,
    target_pos: tuple[float, float, float],
) -> tuple[float, float, float, float]:
    """Return ``(forward_back, left_right, up_down, dist_3d)`` from camera pivot to target in Ly."""
    dx = target_pos[0] - cam.pivot_pos[0]
    dy = target_pos[1] - cam.pivot_pos[1]
    dz = target_pos[2] - cam.pivot_pos[2]
    fx, fz, rx, rz = _camera_xz_basis(cam)
    fb = dx * fx + dz * fz
    lr = dx * rx + dz * rz
    ud = dy
    dist = math.sqrt(dx * dx + dy * dy + dz * dz)
    return fb, lr, ud, dist


def compute_snap_pulse(
    cam: GalaxyMapCameraView,
    target_pos: tuple[float, float, float],
    *,
    horiz_gain: float = _INITIAL_HORIZ_GAIN,
    vert_gain: float = _INITIAL_VERT_GAIN,
    zoom_rate: float = _INITIAL_ZOOM_RATE,
) -> tuple[str, str, float, float] | None:
    """Compute ``(role, group, expected_delta, duration_s)`` or None when already at target."""
    fb, lr, ud, dist = project_camera_error(cam, target_pos)
    zoom = max(1.0, float(cam.zoom))
    h_speed = max(_MIN_HORIZ_SPEED_LY_S, zoom * max(_GAIN_MIN, float(horiz_gain)))
    v_speed = max(_MIN_VERT_SPEED_LY_S, zoom * max(_GAIN_MIN, float(vert_gain)))
    z_rate = max(_ZOOM_RATE_MIN, float(zoom_rate))

    # Zoom out when far and current zoom would make panning sluggish.
    if dist > 60.0 and zoom < min(dist * 0.45, 2500.0) and (dist / h_speed) > 1.8:
        target_zoom = min(max(dist * 0.5, 40.0), 2500.0)
        ratio = max(1.05, target_zoom / zoom)
        dur = max(0.06, min(0.45, math.log(ratio) / z_rate))
        return 'zoom_out', 'zoom', math.log(ratio), dur

    # Zoom back in once near the target so Elite streams local stars and hover snaps cleanly.
    if dist <= 22.0 and zoom > 200.0:
        target_zoom = 140.0
        ratio = max(1.05, zoom / target_zoom)
        dur = max(0.06, min(0.50, math.log(ratio) / z_rate))
        return 'zoom_in', 'zoom', -math.log(ratio), dur

    if dist <= 1.5 and zoom > 55.0:
        target_zoom = 40.0
        ratio = max(1.05, zoom / target_zoom)
        dur = max(0.05, min(0.30, math.log(ratio) / z_rate))
        return 'zoom_in', 'zoom', -math.log(ratio), dur

    axes = (
        (abs(fb), fb, 'forward', 'backward', 'fb', h_speed),
        (abs(lr), lr, 'right', 'left', 'lr', h_speed),
        (abs(ud), ud, 'up', 'down', 'ud', v_speed),
    )
    abs_err, signed_err, pos_role, neg_role, group, speed = max(axes, key=lambda item: item[0])
    if abs_err < _CLOSE_ERR_LY:
        if zoom > 28.0:
            dur = max(0.05, min(0.18, math.log(zoom / 24.0) / z_rate))
            return 'zoom_in', 'zoom', -math.log(zoom / 24.0), dur
        return None

    role = pos_role if signed_err > 0 else neg_role
    max_pulse = 0.70 if abs_err > 20.0 else (0.40 if abs_err > 2.5 else 0.16)
    dur = max(0.03, min(max_pulse, (abs_err / speed) * _DAMPING))
    expected = math.copysign(min(abs_err, speed * dur), signed_err)
    return role, group, expected, dur


def _fmt_ly(val: float) -> str:
    av = abs(val)
    if av >= 100.0:
        return f'{round(av):.0f}'
    return f'{av:.1f}'.rstrip('0').rstrip('.')


def format_snap_result(result: GalaxyMapSnapResult) -> str:
    """Format a concise bilingual NVDA announcement for ``GalaxyMapSnapResult``."""
    name = result.star_system
    if result.status == 'selected':
        return pick(f'{name} 선택됨', f'{name} selected')
    if result.status == 'already_selected':
        return pick(f'{name} 이미 선택되어 있습니다', f'{name} is already selected')
    if result.status == 'cancelled':
        return pick('성계 이동을 취소했습니다', 'Cancelled moving to star')
    if result.distance_ly is not None and math.isfinite(result.distance_ly):
        d = _fmt_ly(result.distance_ly)
        return pick(
            f'{name} 자동 선택 실패, 남은 거리 {d}광년. Left Alt+C로 복사할 수 있습니다',
            f'Could not select {name} automatically, {d} ly remaining. Press Left Alt+C to copy its name',
        )
    return pick(
        f'{name} 자동 선택 실패. Left Alt+C로 복사할 수 있습니다',
        f'Could not select {name} automatically. Press Left Alt+C to copy its name',
    )


class GalaxyMapSnapAssist:
    """Single-flight worker moving the 3D Galaxy Map cursor onto a chosen star and pressing UI_Select."""

    def __init__(
        self,
        *,
        camera_reader: Callable[[], GalaxyMapCameraView | None],
        key_sender: Callable[[str, tuple[str, ...], float], bool],
        context_ok: Callable[[], bool],
        on_complete: Callable[[GalaxyMapSnapResult], None],
        human_input_probe: Callable[[], tuple[bool, int]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        clock_ns: Callable[[], int] = time.monotonic_ns,
        sleep_fn: Callable[[float], None] | None = None,
        max_elapsed_s: float = _MAX_ELAPSED_S,
        max_pulses: int = _MAX_PULSES,
    ) -> None:
        self._camera_reader = camera_reader
        self._key_sender = key_sender
        self._context_ok = context_ok
        self._on_complete = on_complete
        self._human_input_probe = human_input_probe
        self._clock = clock
        self._clock_ns = clock_ns
        self._sleep_fn = sleep_fn
        self._max_elapsed_s = max(0.5, float(max_elapsed_s))
        self._max_pulses = max(1, int(max_pulses))

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._closed = False
        self._active = False
        self._gen = 0
        self._target_name = ''
        self._target_addr = 0
        self._cancel_event = threading.Event()
        self._pending_req: tuple[
            int, GalaxyMapStarView, dict[str, tuple[str, tuple[str, ...]]], threading.Event, int,
        ] | None = None
        self._thread: threading.Thread | None = None
        self._horiz_gain = _INITIAL_HORIZ_GAIN
        self._vert_gain = _INITIAL_VERT_GAIN
        self._zoom_rate = _INITIAL_ZOOM_RATE
        self._last_result: GalaxyMapSnapResult | None = None

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                'active': self._active,
                'target_system': self._target_name if self._active else None,
                'target_address': self._target_addr if self._active else None,
                'horiz_gain': round(self._horiz_gain, 3),
                'vert_gain': round(self._vert_gain, 3),
                'last_status': self._last_result.status if self._last_result is not None else None,
                'last_reason': self._last_result.reason if self._last_result is not None else None,
            }

    def _ensure_worker_locked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        t = threading.Thread(
            target=self._worker_loop,
            name='galaxy-map-snap-actor',
            daemon=True,
        )
        self._thread = t
        t.start()

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._closed and self._pending_req is None:
                    self._cond.wait()
                if self._closed:
                    return
                req = self._pending_req
                self._pending_req = None
            if req is None:
                continue
            gen, star, keys, cancel_ev, start_human_ns = req
            try:
                self._run(gen, star, keys, cancel_ev, start_human_ns=start_human_ns)
            except Exception:
                self._finish(
                    gen,
                    GalaxyMapSnapResult('failed', star.star_system, int(star.system_address), 0.0, 0, 'unexpected_error'),
                )

    def start_snap(self, star: GalaxyMapStarView, *, bindings: dict[str, Any] | None = None) -> bool:
        """Start moving the 3D cursor toward *star* on a serialized actor thread, replacing any prior run."""
        keys = resolve_galaxy_map_keys(bindings)
        start_human_ns = 0
        if self._human_input_probe is not None:
            try:
                _, start_human_ns = self._human_input_probe()
            except Exception:
                start_human_ns = self._clock_ns()
        with self._cond:
            if self._closed:
                return False
            self._gen += 1
            gen = self._gen
            self._cancel_event.set()
            cancel_ev = threading.Event()
            self._cancel_event = cancel_ev
            self._active = True
            self._target_name = star.star_system
            self._target_addr = int(star.system_address)
            self._pending_req = (gen, star, keys, cancel_ev, start_human_ns)
            self._ensure_worker_locked()
            self._cond.notify_all()
        return True

    def cancel(self, *, silent: bool = False) -> bool:
        """Cancel any active cursor snap immediately without waiting for an in-flight key hold."""
        with self._cond:
            if not self._active:
                return False
            self._gen += 1
            self._active = False
            self._pending_req = None
            self._cancel_event.set()
            res = GalaxyMapSnapResult(
                'cancelled',
                self._target_name,
                self._target_addr,
                0.0,
                0,
                'cancelled',
                silent=bool(silent),
            )
            self._last_result = res
            self._cond.notify_all()
        try:
            self._on_complete(res)
        except Exception:
            pass
        return True

    def close(self) -> None:
        """Shut down permanently and join any active worker briefly."""
        with self._cond:
            self._closed = True
            self._gen += 1
            self._active = False
            self._pending_req = None
            self._cancel_event.set()
            t = self._thread
            self._cond.notify_all()
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.5)

    def _wait(self, cancel_ev: threading.Event, seconds: float) -> bool:
        if seconds <= 0:
            return not cancel_ev.is_set()
        if self._sleep_fn is not None:
            self._sleep_fn(seconds)
            return not cancel_ev.is_set()
        return not cancel_ev.wait(timeout=seconds)

    def _human_interrupted(self, start_human_ns: int) -> bool:
        if self._human_input_probe is None:
            return False
        try:
            keys_held, last_ns = self._human_input_probe()
        except Exception:
            return False
        if keys_held:
            return True
        return last_ns > 0 and last_ns > start_human_ns

    def _finish(self, gen: int, result: GalaxyMapSnapResult) -> None:
        emit = False
        with self._lock:
            if gen == self._gen:
                self._active = False
                self._last_result = result
                emit = True
        if emit:
            try:
                self._on_complete(result)
            except Exception:
                pass

    def _run(
        self,
        gen: int,
        star: GalaxyMapStarView,
        keys: dict[str, tuple[str, tuple[str, ...]]],
        cancel_ev: threading.Event,
        *,
        start_human_ns: int | None = None,
    ) -> None:
        start_mono = float(self._clock())
        if start_human_ns is None:
            start_human_ns = 0
            if self._human_input_probe is not None:
                try:
                    _, start_human_ns = self._human_input_probe()
                except Exception:
                    start_human_ns = self._clock_ns()

        target_addr = int(star.system_address)
        target_pos = star.star_pos
        pulses = 0
        read_fails = 0
        stall_streak = 0
        wrong_dir_streak = 0
        select_attempts = 0
        close_no_hover = 0
        last_dist: float | None = None
        last_pulse: tuple[GalaxyMapCameraView, str, float, float] | None = None

        with self._lock:
            horiz_gain = self._horiz_gain
            vert_gain = self._vert_gain
            zoom_rate = self._zoom_rate

        def _aborted() -> GalaxyMapSnapResult | None:
            with self._lock:
                stale = self._closed or gen != self._gen
            if stale or cancel_ev.is_set():
                return GalaxyMapSnapResult('cancelled', star.star_system, target_addr, last_dist, pulses, 'superseded', silent=True)
            if not self._context_ok():
                return GalaxyMapSnapResult('cancelled', star.star_system, target_addr, last_dist, pulses, 'context_lost', silent=True)
            if self._human_interrupted(start_human_ns):
                return GalaxyMapSnapResult('cancelled', star.star_system, target_addr, last_dist, pulses, 'human_input', silent=False)
            return None

        while True:
            ab = _aborted()
            if ab is not None:
                self._finish(gen, ab)
                return
            if (float(self._clock()) - start_mono) > self._max_elapsed_s:
                self._finish(gen, GalaxyMapSnapResult('failed', star.star_system, target_addr, last_dist, pulses, 'timeout'))
                return
            if pulses >= self._max_pulses:
                self._finish(gen, GalaxyMapSnapResult('failed', star.star_system, target_addr, last_dist, pulses, 'max_pulses'))
                return

            try:
                cam = self._camera_reader()
            except Exception:
                cam = None
            if cam is None:
                read_fails += 1
                if read_fails >= _MAX_READ_FAILURES:
                    self._finish(gen, GalaxyMapSnapResult('failed', star.star_system, target_addr, last_dist, pulses, 'camera_unavailable'))
                    return
                self._wait(cancel_ev, 0.05)
                continue
            read_fails = 0

            # Update adaptive gain estimates from the previous pulse's observed displacement.
            if last_pulse is not None:
                prev_cam, group, expected_delta, dur_s = last_pulse
                last_pulse = None
                if group == 'zoom':
                    if prev_cam.zoom > 0.5 and cam.zoom > 0.5:
                        actual_ln = math.log(cam.zoom / prev_cam.zoom)
                        if abs(actual_ln) < 0.005:
                            stall_streak += 1
                        elif actual_ln * expected_delta < -0.02:
                            wrong_dir_streak += 1
                        else:
                            stall_streak = 0
                            wrong_dir_streak = 0
                            if dur_s >= 0.04:
                                obs_rate = abs(actual_ln) / dur_s
                                zoom_rate = max(_ZOOM_RATE_MIN, min(_ZOOM_RATE_MAX, 0.65 * zoom_rate + 0.35 * obs_rate))
                                with self._lock:
                                    self._zoom_rate = zoom_rate
                else:
                    fx, fz, rx, rz = _camera_xz_basis(prev_cam)
                    mv_x = cam.pivot_pos[0] - prev_cam.pivot_pos[0]
                    mv_y = cam.pivot_pos[1] - prev_cam.pivot_pos[1]
                    mv_z = cam.pivot_pos[2] - prev_cam.pivot_pos[2]
                    if group == 'fb':
                        moved = mv_x * fx + mv_z * fz
                    elif group == 'lr':
                        moved = mv_x * rx + mv_z * rz
                    else:
                        moved = mv_y
                    if abs(moved) < 0.03:
                        stall_streak += 1
                    elif moved * expected_delta < 0 and abs(moved) > max(0.4, 0.25 * abs(expected_delta)):
                        wrong_dir_streak += 1
                    else:
                        stall_streak = 0
                        wrong_dir_streak = 0
                        if dur_s >= 0.04 and abs(moved) > 0.05:
                            pz = max(1.0, float(prev_cam.zoom))
                            obs_gain = (abs(moved) / dur_s) / pz
                            if group == 'ud':
                                vert_gain = max(_GAIN_MIN, min(_GAIN_MAX, 0.65 * vert_gain + 0.35 * obs_gain))
                            else:
                                horiz_gain = max(_GAIN_MIN, min(_GAIN_MAX, 0.65 * horiz_gain + 0.35 * obs_gain))
                            with self._lock:
                                self._horiz_gain = horiz_gain
                                self._vert_gain = vert_gain
                                self._zoom_rate = zoom_rate

                if stall_streak >= _MAX_STALL_STREAK:
                    self._finish(gen, GalaxyMapSnapResult('failed', star.star_system, target_addr, last_dist, pulses, 'stalled'))
                    return
                if wrong_dir_streak >= _MAX_WRONG_DIR_STREAK:
                    self._finish(gen, GalaxyMapSnapResult('failed', star.star_system, target_addr, last_dist, pulses, 'wrong_direction'))
                    return

            if cam.selected_system_address == target_addr:
                st = 'already_selected' if (pulses == 0 and select_attempts == 0) else 'selected'
                self._finish(gen, GalaxyMapSnapResult(st, star.star_system, target_addr, 0.0, pulses, 'selected'))
                return

            _, _, _, dist = project_camera_error(cam, target_pos)
            last_dist = dist

            if cam.hovered_system_address == target_addr:
                ab = _aborted()
                if ab is not None:
                    self._finish(gen, ab)
                    return
                select_attempts += 1
                sel_key, sel_mods = keys['select']
                try:
                    sent = bool(self._key_sender(sel_key, sel_mods, 0.06 if select_attempts == 1 else 0.08))
                except Exception:
                    sent = False
                if not sent:
                    self._finish(gen, GalaxyMapSnapResult('failed', star.star_system, target_addr, last_dist, pulses, 'select_send_failed'))
                    return
                pulses += 1
                self._wait(cancel_ev, 0.14)
                ab = _aborted()
                if ab is not None:
                    self._finish(gen, ab)
                    return
                if select_attempts >= _MAX_SELECT_ATTEMPTS:
                    try:
                        cam_chk = self._camera_reader()
                    except Exception:
                        cam_chk = None
                    if cam_chk is not None and cam_chk.selected_system_address == target_addr:
                        self._finish(gen, GalaxyMapSnapResult('selected', star.star_system, target_addr, 0.0, pulses, 'selected'))
                    else:
                        self._finish(gen, GalaxyMapSnapResult('failed', star.star_system, target_addr, last_dist, pulses, 'select_unconfirmed'))
                    return
                continue

            plan = compute_snap_pulse(
                cam,
                target_pos,
                horiz_gain=horiz_gain,
                vert_gain=vert_gain,
                zoom_rate=zoom_rate,
            )
            if plan is None:
                close_no_hover += 1
                if close_no_hover >= _MAX_CLOSE_NO_HOVER:
                    self._finish(gen, GalaxyMapSnapResult('failed', star.star_system, target_addr, last_dist, pulses, 'no_hover_at_target'))
                    return
                self._wait(cancel_ev, 0.10)
                continue
            close_no_hover = 0

            role, group, expected_delta, dur_s = plan
            key, mods = keys[role]
            ab = _aborted()
            if ab is not None:
                self._finish(gen, ab)
                return
            try:
                sent = bool(self._key_sender(key, mods, dur_s))
            except Exception:
                sent = False
            if not sent:
                self._finish(gen, GalaxyMapSnapResult('failed', star.star_system, target_addr, last_dist, pulses, 'key_send_failed'))
                return
            pulses += 1
            last_pulse = (cam, group, expected_delta, dur_s)
            settle_s = 0.08 if dist <= 5.0 else 0.06
            self._wait(cancel_ev, settle_s)
