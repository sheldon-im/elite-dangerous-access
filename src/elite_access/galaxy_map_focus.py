"""Sighted-order MapUIApp focus zone switcher, edge cues, and verified UI key resolver.

100% read-only against Elite Dangerous: navigates strictly by sending verified
player UI bindings (`UI_Up`/`UI_Down`/`UI_Left`/`UI_Right`/`UI_Back`) while
reading live Scaleform `UIFocusSnapshot` state between pulses.
"""
from __future__ import annotations

import math
import threading
import time
from typing import Any, Callable

from .galaxy_map_focus_helpers import (
    MapZoneSwitchResult,
    compute_next_map_zone,
    extract_boundary_from_snapshot,
    format_map_edge_cue,
    format_map_zone_cue,
    format_zone_switch_result,
    resolve_map_ui_nav_bindings,
    should_reenter_map_subpanel_on_down,
)

__all__ = (
    'GalaxyMapFocusController',
    'MapZoneSwitchResult',
    'compute_next_map_zone',
    'extract_boundary_from_snapshot',
    'format_map_edge_cue',
    'format_map_zone_cue',
    'format_zone_switch_result',
    'resolve_map_ui_nav_bindings',
    'should_reenter_map_subpanel_on_down',
)


class GalaxyMapFocusController:
    """Single-thread serialized closed-loop zone switcher for Galaxy Map & System Map (`Tab` / `Shift+Tab`)."""

    MAX_PULSES = 16
    MAX_RETARGET_PULSES = 32
    PULSE_HOLD_S = 0.032
    SETTLE_POLL_S = 0.010
    SETTLE_WAIT_S = 0.28
    POST_PULSE_MIN_WAIT_S = 0.012
    SAME_KEY_COOLDOWN_S = 0.024

    def __init__(
        self,
        *,
        snapshot_reader: Callable[[], tuple[Any | None, int | None]],
        key_sender: Callable[[str, tuple[str, ...], float], bool],
        context_ok: Callable[[], bool],
        on_complete: Callable[[MapZoneSwitchResult], None],
        focus_refresher: Callable[[], tuple[Any | None, int | None]] | None = None,
        speech_suppressor: Callable[[bool], None] | None = None,
        human_input_probe: Callable[[], tuple[bool, int]] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self._snapshot_reader = snapshot_reader
        self._focus_refresher = focus_refresher
        self._speech_suppressor = speech_suppressor
        self._key_sender = key_sender
        self._context_ok = context_ok
        self._on_complete = on_complete
        self._human_input_probe = human_input_probe
        self._sleep = sleep_fn
        self._clock_ns = clock_ns
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._suppress_lock = threading.Lock()
        self._active = False
        self._closed = False
        self._suppressed = False
        self._suppressed_delivered = False
        self._gen = 0
        self._req_seq = 0
        self._req_mode: str = 'zone_switch'
        self._desired_target: str | None = None
        self._req_initial_zone: str | None = None
        self._req_meta: dict[str, Any] | None = None
        self._req_send_map: dict[str, tuple[str, tuple[str, ...]] | None] = {}
        self._req_start_human_ns = 0
        self._req_started_ns = 0
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_status: dict[str, Any] = {'active': False, 'last_target': None, 'last_status': None}

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._last_status)

    def _sync_speech_suppressed(self) -> None:
        fn = self._speech_suppressor
        if fn is None:
            return
        with self._suppress_lock:
            with self._lock:
                desired = self._suppressed
            if desired == self._suppressed_delivered:
                return
            self._suppressed_delivered = desired
            try:
                fn(desired)
            except Exception:
                pass

    def _ensure_worker_locked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        th = threading.Thread(
            target=self._worker_loop,
            name='galaxy-map-focus-actor',
            daemon=True,
        )
        self._thread = th
        th.start()

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._closed and not (self._active and self._desired_target is not None):
                    self._cond.wait()
                if self._closed:
                    return
                gen = self._gen
                req_seq = self._req_seq
                req_mode = self._req_mode
                init_zone = self._req_initial_zone
                target = self._desired_target
                meta = dict(self._req_meta) if isinstance(self._req_meta, dict) else {}
                send_map = dict(self._req_send_map)
                start_human_ns = self._req_start_human_ns
                started_ns = self._req_started_ns
            if target is None:
                continue
            try:
                if req_mode == 'subpanel_reentry':
                    self._execute_subpanel_reentry(gen, meta, send_map, start_human_ns, started_ns)
                else:
                    self._execute_switch(gen, req_seq, init_zone, target, meta, send_map, start_human_ns, started_ns)
            except Exception:
                deliver_err = False
                with self._cond:
                    if gen == self._gen:
                        self._active = False
                        self._desired_target = None
                        self._req_mode = 'zone_switch'
                        self._suppressed = False
                        self._last_status = {
                            'active': False,
                            'last_target': target,
                            'last_status': 'failed',
                            'landed_zone': None,
                            'pulses': 0,
                            'reason': 'unexpected_error',
                            'elapsed_ms': None,
                        }
                        deliver_err = True
                    self._cond.notify_all()
                self._sync_speech_suppressed()
                if deliver_err:
                    try:
                        self._on_complete(MapZoneSwitchResult('failed', target, None, 0, 'unexpected_error'))
                    except Exception:
                        pass

    def cancel(self, *, silent: bool = True) -> bool:
        with self._cond:
            if not self._active:
                return False
            self._gen += 1
            self._cancel.set()
            self._active = False
            self._desired_target = None
            self._req_mode = 'zone_switch'
            self._suppressed = False
            self._last_status = {**self._last_status, 'active': False, 'last_status': 'cancelled'}
            self._cond.notify_all()
        self._sync_speech_suppressed()
        if not silent:
            self._on_complete(MapZoneSwitchResult('cancelled', '', None, 0, 'cancelled', silent=False))
        return True

    def reset(self) -> None:
        self.cancel(silent=True)

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._gen += 1
            self._cancel.set()
            self._active = False
            self._desired_target = None
            self._req_mode = 'zone_switch'
            self._suppressed = False
            th = self._thread
            self._cond.notify_all()
        self._sync_speech_suppressed()
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=0.5)

    def _safe_read_snapshot(self) -> tuple[Any | None, int | None]:
        try:
            res = self._snapshot_reader()
            if isinstance(res, tuple) and len(res) == 2:
                return res[0], res[1]
            return res, None
        except Exception:
            return None, None

    @staticmethod
    def _focus_identity(snap: Any | None, meta: dict[str, Any] | None) -> tuple[Any, ...]:
        m = meta if isinstance(meta, dict) else {}
        texts = getattr(snap, 'texts', ()) if snap is not None else ()
        return (
            m.get('zone'),
            m.get('subzone'),
            m.get('group_index'),
            m.get('item_index'),
            getattr(snap, 'control_name', None) if snap is not None else None,
            getattr(snap, 'control_class', None) if snap is not None else None,
            tuple(texts) if isinstance(texts, (tuple, list)) else (),
        )

    def _safe_refresh_snapshot(self) -> tuple[Any | None, int | None]:
        fn = self._focus_refresher or self._snapshot_reader
        try:
            res = fn()
            if isinstance(res, tuple) and len(res) == 2:
                return res[0], res[1]
            return res, None
        except Exception:
            return None, None

    def _now_s(self) -> float:
        return int(self._clock_ns()) / 1_000_000_000.0

    def _wait_fresh_meta(
        self,
        prev_ns: int | None,
        prev_ident: tuple[Any, ...],
        gen: int,
        start_human_ns: int,
    ) -> tuple[dict[str, Any] | None, Any | None, int | None, bool, bool, bool]:
        """Poll for a post-pulse focus snapshot; return ``(meta, snap, ts_ns, fresh, changed, aborted)``."""
        if self._is_aborted(gen, start_human_ns):
            return None, None, prev_ns, False, False, True
        if self.POST_PULSE_MIN_WAIT_S > 0.0:
            self._sleep(self.POST_PULSE_MIN_WAIT_S)
        deadline = self._now_s() + self.SETTLE_WAIT_S
        max_polls = max(1, int(math.ceil(self.SETTLE_WAIT_S / max(self.SETTLE_POLL_S, 1e-4))) + 1)
        polls = 0
        last_snap, last_ts = None, prev_ns
        saw_fresh_ts = False
        focus_changed = False
        while True:
            if self._is_aborted(gen, start_human_ns):
                return None, last_snap, last_ts, saw_fresh_ts, focus_changed, True
            polls += 1
            snap, ts = self._safe_refresh_snapshot()
            if snap is not None:
                last_snap, last_ts = snap, ts
                meta_cand = getattr(snap, 'map_focus_meta', None)
                meta_dict = meta_cand if isinstance(meta_cand, dict) else None
                if ts is not None and (prev_ns is None or ts != prev_ns):
                    saw_fresh_ts = True
                if self._focus_identity(snap, meta_dict) != prev_ident:
                    focus_changed = True
                if saw_fresh_ts and focus_changed:
                    break
            if self._now_s() >= deadline or polls >= max_polls:
                break
            self._sleep(self.SETTLE_POLL_S)
        meta = getattr(last_snap, 'map_focus_meta', None) if last_snap is not None else None
        return (
            (meta if isinstance(meta, dict) else None),
            last_snap,
            last_ts,
            saw_fresh_ts,
            focus_changed,
            False,
        )

    def _is_aborted(self, gen: int, start_human_ns: int) -> bool:
        with self._lock:
            if self._closed or gen != self._gen or self._cancel.is_set():
                return True
        if not self._context_ok():
            return True
        if self._human_input_probe is not None:
            try:
                _held, cur_ns = self._human_input_probe()
                if cur_ns > start_human_ns:
                    return True
            except Exception:
                pass
        return False

    def start_zone_switch(
        self,
        direction: int,
        *,
        snapshot: Any | None = None,
        bindings: dict | None = None,
    ) -> bool:
        """Start or retarget the single serialized zone-switch actor (`+1` Tab, `-1` Shift+Tab)."""
        if not self._context_ok():
            self.cancel(silent=True)
            return False
        if snapshot is None:
            snapshot, _ = self._safe_read_snapshot()
        if snapshot is not None and getattr(snapshot, 'is_editing', False):
            self.cancel(silent=True)
            return False
        meta = getattr(snapshot, 'map_focus_meta', None) if snapshot is not None else None
        if isinstance(meta, dict) and meta.get('zone') == 'popup':
            self.cancel(silent=True)
            return False

        nav = resolve_map_ui_nav_bindings(bindings)
        send_map: dict[str, tuple[str, tuple[str, ...]] | None] = nav['send']
        start_human_ns = 0
        if self._human_input_probe is not None:
            try:
                _held, start_human_ns = self._human_input_probe()
            except Exception:
                start_human_ns = 0
        now_ns = int(self._clock_ns())

        # Fast-path retarget when the actor is already active, even across a 1-frame empty snapshot.
        retarget_attempted = False
        retarget_started = False
        unavailable_zone: str | None = None
        with self._cond:
            if self._closed:
                return False
            if self._active and self._desired_target is not None and self._req_mode == 'zone_switch':
                retarget_attempted = True
                eff_meta = meta if isinstance(meta, dict) else (self._req_meta if isinstance(self._req_meta, dict) else {})
                top_vis = bool(eff_meta.get('top_search_visible', True))
                rhs_vis = bool(eff_meta.get('right_panel_visible', False))
                base_zone = self._desired_target
                target = compute_next_map_zone(
                    base_zone,
                    reverse=(direction < 0),
                    top_search_visible=top_vis,
                    right_panel_visible=rhs_vis,
                )
                if not target:
                    unavailable_zone = base_zone
                else:
                    self._desired_target = target
                    self._req_seq += 1
                    self._req_send_map = send_map
                    self._req_start_human_ns = start_human_ns
                    self._req_started_ns = now_ns
                    if isinstance(meta, dict):
                        self._req_meta = dict(meta)
                    self._last_status = {'active': True, 'last_target': target, 'last_status': 'running'}
                    self._cond.notify_all()
                    retarget_started = True
        if retarget_attempted:
            if not retarget_started:
                self.cancel(silent=True)
                self._on_complete(MapZoneSwitchResult('unavailable', '', unavailable_zone, 0, 'single_zone', elapsed_ms=0))
                return False
            self._sync_speech_suppressed()
            return True

        if not isinstance(meta, dict) and self._focus_refresher is not None:
            refreshed_snap, _ = self._safe_refresh_snapshot()
            if refreshed_snap is not None:
                if getattr(refreshed_snap, 'is_editing', False):
                    self.cancel(silent=True)
                    return False
                refreshed_meta = getattr(refreshed_snap, 'map_focus_meta', None)
                if isinstance(refreshed_meta, dict):
                    snapshot = refreshed_snap
                    meta = refreshed_meta
        if not isinstance(meta, dict):
            self.cancel(silent=True)
            self._on_complete(MapZoneSwitchResult('unavailable', '', None, 0, 'no_map_meta', elapsed_ms=0))
            return False
        cur_zone = meta.get('zone')
        if cur_zone == 'popup':
            self.cancel(silent=True)
            return False

        top_vis = bool(meta.get('top_search_visible', True))
        rhs_vis = bool(meta.get('right_panel_visible', False))
        started = False
        with self._cond:
            if self._closed:
                return False
            if self._active and self._desired_target is not None and self._req_mode == 'zone_switch':
                base_zone = self._desired_target
                target = compute_next_map_zone(
                    base_zone,
                    reverse=(direction < 0),
                    top_search_visible=top_vis,
                    right_panel_visible=rhs_vis,
                )
                if not target:
                    unavailable_zone = base_zone
                else:
                    self._desired_target = target
                    self._req_seq += 1
                    self._req_meta = dict(meta)
                    self._req_send_map = send_map
                    self._req_start_human_ns = start_human_ns
                    self._req_started_ns = now_ns
                    self._last_status = {'active': True, 'last_target': target, 'last_status': 'running'}
                    self._cond.notify_all()
                    started = True
            else:
                target = compute_next_map_zone(
                    cur_zone,
                    reverse=(direction < 0),
                    top_search_visible=top_vis,
                    right_panel_visible=rhs_vis,
                )
                if not target:
                    unavailable_zone = cur_zone
                else:
                    self._gen += 1
                    self._cancel = threading.Event()
                    self._active = True
                    self._suppressed = True
                    self._req_seq += 1
                    self._req_mode = 'zone_switch'
                    self._desired_target = target
                    self._req_initial_zone = cur_zone
                    self._req_meta = dict(meta)
                    self._req_send_map = send_map
                    self._req_start_human_ns = start_human_ns
                    self._req_started_ns = now_ns
                    self._last_status = {'active': True, 'last_target': target, 'last_status': 'running'}
                    self._ensure_worker_locked()
                    self._cond.notify_all()
                    started = True
        if not started:
            self.cancel(silent=True)
            self._on_complete(MapZoneSwitchResult('unavailable', '', unavailable_zone, 0, 'single_zone', elapsed_ms=0))
            return False
        self._sync_speech_suppressed()
        return True

    def start_subpanel_reentry(
        self,
        *,
        snapshot: Any | None = None,
        bindings: dict | None = None,
    ) -> bool:
        """Perform a verified one-shot UI_Left -> UI_Right re-entry into a MapUIApp subpanel."""
        if not self._context_ok():
            return False
        if snapshot is None:
            snapshot, _ = self._safe_read_snapshot()
        if not should_reenter_map_subpanel_on_down(snapshot):
            return False
        meta = snapshot.map_focus_meta
        nav = resolve_map_ui_nav_bindings(bindings)
        send_map: dict[str, tuple[str, tuple[str, ...]] | None] = nav['send']
        if not send_map.get('UI_Left') or not send_map.get('UI_Right'):
            return False
        start_human_ns = 0
        if self._human_input_probe is not None:
            try:
                _held, start_human_ns = self._human_input_probe()
            except Exception:
                start_human_ns = 0
        now_ns = int(self._clock_ns())
        with self._cond:
            if self._closed or self._active:
                return False
            self._gen += 1
            self._cancel = threading.Event()
            self._active = True
            self._suppressed = True
            self._req_seq += 1
            self._req_mode = 'subpanel_reentry'
            self._desired_target = 'subpanel_reentry'
            self._req_initial_zone = 'left_menu'
            self._req_meta = dict(meta)
            self._req_send_map = send_map
            self._req_start_human_ns = start_human_ns
            self._req_started_ns = now_ns
            self._last_status = {'active': True, 'last_target': 'subpanel_reentry', 'last_status': 'running'}
            self._ensure_worker_locked()
            self._cond.notify_all()
        self._sync_speech_suppressed()
        return True

    def _execute_subpanel_reentry(
        self,
        gen: int,
        meta: dict[str, Any],
        send_map: dict[str, tuple[str, tuple[str, ...]] | None],
        start_human_ns: int,
        started_ns: int = 0,
    ) -> None:
        if started_ns <= 0:
            started_ns = int(self._clock_ns())
        pulses = 0
        trace_steps: list[str] = []
        result: MapZoneSwitchResult | None = None
        deliver_result = False
        init_snap, last_ts = self._safe_read_snapshot()
        cur_ident = self._focus_identity(init_snap, meta)

        def _elapsed_ms() -> int:
            return max(0, (int(self._clock_ns()) - started_ns) // 1_000_000)

        def _pulse(action: str) -> tuple[dict[str, Any] | None, Any | None, int | None, bool, bool, bool, bool]:
            nonlocal pulses, last_ts, cur_ident
            spec = send_map.get(action)
            if not spec or self._is_aborted(gen, start_human_ns):
                return None, None, last_ts, False, False, True, False
            key, mods = spec
            try:
                sent = bool(self._key_sender(key, mods, self.PULSE_HOLD_S))
            except Exception:
                return None, None, last_ts, False, False, False, False
            if not sent:
                return None, None, last_ts, False, False, False, False
            pulses += 1
            cur_z, cur_s = meta.get('zone'), meta.get('subzone')
            new_meta, new_snap, new_ts, saw_fresh, changed, aborted = self._wait_fresh_meta(
                last_ts, cur_ident, gen, start_human_ns,
            )
            landed_z = new_meta.get('zone') if new_meta is not None else cur_z
            landed_s = new_meta.get('subzone') if new_meta is not None else cur_s
            trace_steps.append(f'{cur_z}/{cur_s}:{action}->{landed_z}/{landed_s}(f={int(saw_fresh)},c={int(changed)})')
            last_ts = new_ts
            if new_snap is not None:
                cur_ident = self._focus_identity(new_snap, new_meta if new_meta is not None else meta)
            return new_meta, new_snap, new_ts, saw_fresh, changed, aborted, True

        with self._lock:
            if gen == self._gen and not self._closed and not self._suppressed:
                self._suppressed = True
        self._sync_speech_suppressed()
        try:
            new_meta, _new_snap, _new_ts, saw_fresh, changed, aborted, sent_ok = _pulse('UI_Left')
            if aborted:
                result = MapZoneSwitchResult(
                    'cancelled', 'subpanel_reentry', meta.get('zone'), pulses, 'aborted',
                    silent=True, trace=tuple(trace_steps), elapsed_ms=_elapsed_ms(),
                )
            elif not sent_ok:
                result = MapZoneSwitchResult(
                    'failed', 'subpanel_reentry', meta.get('zone'), pulses, 'key_send_failed',
                    trace=tuple(trace_steps), elapsed_ms=_elapsed_ms(),
                )
            elif not (
                saw_fresh
                and changed
                and isinstance(new_meta, dict)
                and new_meta.get('zone') == 'left_menu'
                and new_meta.get('subzone') in ('left_level1', 'left_level0')
            ):
                landed = new_meta.get('zone') if isinstance(new_meta, dict) else meta.get('zone')
                result = MapZoneSwitchResult(
                    'failed', 'subpanel_reentry', landed, pulses, 'reentry_left_unconfirmed',
                    trace=tuple(trace_steps), elapsed_ms=_elapsed_ms(),
                )
            else:
                meta = new_meta
                with self._lock:
                    if gen == self._gen:
                        self._req_meta = dict(new_meta)
                new_meta2, _new_snap2, _new_ts2, _fresh2, _chg2, aborted2, sent_ok2 = _pulse('UI_Right')
                if aborted2:
                    result = MapZoneSwitchResult(
                        'cancelled', 'subpanel_reentry', meta.get('zone'), pulses, 'aborted',
                        silent=True, trace=tuple(trace_steps), elapsed_ms=_elapsed_ms(),
                    )
                elif not sent_ok2:
                    result = MapZoneSwitchResult(
                        'failed', 'subpanel_reentry', meta.get('zone'), pulses, 'key_send_failed',
                        trace=tuple(trace_steps), elapsed_ms=_elapsed_ms(),
                    )
                elif (
                    isinstance(new_meta2, dict)
                    and new_meta2.get('zone') == 'left_menu'
                    and new_meta2.get('subzone') == 'left_subpanel'
                    and not new_meta2.get('container_reentry_needed')
                ):
                    result = MapZoneSwitchResult(
                        'arrived', 'subpanel_reentry', new_meta2.get('zone'), pulses, 'ok',
                        trace=tuple(trace_steps), elapsed_ms=_elapsed_ms(),
                    )
                else:
                    landed = new_meta2.get('zone') if isinstance(new_meta2, dict) else meta.get('zone')
                    result = MapZoneSwitchResult(
                        'failed', 'subpanel_reentry', landed, pulses, 'reentry_stayed_on_container',
                        trace=tuple(trace_steps), elapsed_ms=_elapsed_ms(),
                    )

            with self._cond:
                if gen == self._gen:
                    self._active = False
                    self._desired_target = None
                    self._req_mode = 'zone_switch'
                    self._suppressed = False
                    self._last_status = {
                        'active': False,
                        'last_target': result.target_zone,
                        'last_status': result.status,
                        'landed_zone': result.landed_zone,
                        'pulses': result.pulses,
                        'reason': result.reason,
                        'elapsed_ms': result.elapsed_ms,
                    }
                    deliver_result = True
                self._cond.notify_all()
        finally:
            if not deliver_result:
                with self._cond:
                    if gen == self._gen:
                        self._active = False
                        self._desired_target = None
                        self._req_mode = 'zone_switch'
                        self._suppressed = False
                        self._cond.notify_all()
            self._sync_speech_suppressed()
        if deliver_result and result is not None:
            self._on_complete(result)

    def _run_switch(
        self,
        gen: int,
        initial_zone: str | None,
        target: str,
        meta: dict[str, Any],
        send_map: dict[str, tuple[str, tuple[str, ...]] | None],
        start_human_ns: int,
    ) -> None:
        with self._lock:
            req_seq = self._req_seq
            started_ns = self._req_started_ns or int(self._clock_ns())
        self._execute_switch(gen, req_seq, init_zone=initial_zone, target=target, meta=meta, send_map=send_map, start_human_ns=start_human_ns, started_ns=started_ns)

    def _execute_switch(
        self,
        gen: int,
        cur_req_seq: int,
        init_zone: str | None,
        target: str,
        meta: dict[str, Any],
        send_map: dict[str, tuple[str, tuple[str, ...]] | None],
        start_human_ns: int,
        started_ns: int = 0,
    ) -> None:
        initial_zone = init_zone
        if started_ns <= 0:
            started_ns = int(self._clock_ns())
        pulses = 0
        total_pulses = 0
        climb_left_top = (target == 'left_menu' and initial_zone in ('top_search', 'left_back'))
        back_taps = 0
        top_down_taps = 0
        climb_taps = 0
        level0_back_sent = False
        last_pulse_fresh = True
        no_change_streak = 0
        last_focus_changed = True
        last_state_action: tuple[str | None, str | None, str] | None = None
        last_sent_action: str | None = None
        last_key_up_s = 0.0
        same_state_retries = 0
        trace_steps: list[str] = []
        seen_zone_actions: set[tuple[str | None, str | None, str]] = set()
        fail_reason = 'max_pulses_or_no_progress'
        result: MapZoneSwitchResult | None = None
        deliver_result = False
        init_snap, last_ts = self._safe_read_snapshot()
        cur_ident = self._focus_identity(init_snap, meta)

        def _elapsed_ms() -> int:
            return max(0, (int(self._clock_ns()) - started_ns) // 1_000_000)

        def _apply_retarget_locked() -> bool:
            nonlocal cur_req_seq, target, send_map, start_human_ns, started_ns, climb_left_top
            nonlocal pulses, back_taps, top_down_taps, climb_taps, level0_back_sent
            nonlocal no_change_streak, same_state_retries, last_state_action, fail_reason
            if (
                self._closed
                or self._gen != gen
                or not self._active
                or self._req_seq == cur_req_seq
                or self._desired_target is None
                or total_pulses >= self.MAX_RETARGET_PULSES
            ):
                return False
            cur_req_seq = self._req_seq
            target = self._desired_target
            send_map = dict(self._req_send_map)
            start_human_ns = self._req_start_human_ns
            if self._req_started_ns > 0:
                started_ns = self._req_started_ns
            cur_z = meta.get('zone')
            climb_left_top = (target == 'left_menu' and cur_z in ('top_search', 'left_back'))
            pulses = 0
            back_taps = 0
            top_down_taps = 0
            climb_taps = 0
            if cur_z not in ('left_menu', 'right_panel'):
                level0_back_sent = False
            no_change_streak = 0
            same_state_retries = 0
            last_state_action = None
            fail_reason = 'max_pulses_or_no_progress'
            seen_zone_actions.clear()
            return True

        def _send(action: str) -> bool:
            nonlocal pulses, total_pulses, meta, last_ts, last_pulse_fresh, level0_back_sent
            nonlocal no_change_streak, cur_ident, last_focus_changed, fail_reason
            nonlocal last_state_action, last_sent_action, last_key_up_s, same_state_retries
            spec = send_map.get(action)
            if not spec or pulses >= self.MAX_PULSES or total_pulses >= self.MAX_RETARGET_PULSES:
                return False
            if self._is_aborted(gen, start_human_ns):
                return False
            cur_z = meta.get('zone')
            cur_s = meta.get('subzone')
            state_action = (cur_z, cur_s, action)
            repeatable_step = (
                state_action == ('top_search', 'search_results', 'UI_Down')
                or (climb_left_top and state_action == ('left_menu', 'left_level0', 'UI_Up'))
            )
            same_state_retry = (
                action != 'UI_Back'
                and state_action == last_state_action
                and not last_focus_changed
                and same_state_retries < 2
            )
            if state_action in seen_zone_actions and not (repeatable_step and last_focus_changed) and not same_state_retry:
                fail_reason = 'cycle_detected'
                return False
            if same_state_retry:
                same_state_retries += 1
            if action == 'UI_Back':
                if not last_pulse_fresh or cur_z in ('map_canvas', 'top_search', 'left_back', 'popup', None):
                    return False
                if cur_s in ('left_level0', 'right_level0'):
                    if level0_back_sent:
                        return False
                    level0_back_sent = True
            seen_zone_actions.add(state_action)
            if action == last_sent_action and self.SAME_KEY_COOLDOWN_S > 0.0 and last_key_up_s > 0.0:
                rem = self.SAME_KEY_COOLDOWN_S - (self._now_s() - last_key_up_s)
                if rem > 0.0:
                    self._sleep(rem)
                    if self._is_aborted(gen, start_human_ns):
                        return False
            key, mods = spec
            try:
                sent = bool(self._key_sender(key, mods, self.PULSE_HOLD_S))
            except Exception:
                fail_reason = 'key_send_failed'
                return False
            if not sent:
                fail_reason = 'key_send_failed'
                return False
            last_sent_action = action
            last_key_up_s = self._now_s()
            pulses += 1
            total_pulses += 1
            new_meta, new_snap, new_ts, saw_fresh, changed, aborted = self._wait_fresh_meta(
                last_ts, cur_ident, gen, start_human_ns,
            )
            landed_z = new_meta.get('zone') if new_meta is not None else meta.get('zone')
            landed_s = new_meta.get('subzone') if new_meta is not None else meta.get('subzone')
            trace_steps.append(f'{cur_z}/{cur_s}:{action}->{landed_z}/{landed_s}(f={int(saw_fresh)},c={int(changed)})')
            if aborted:
                return False
            last_ts = new_ts
            last_pulse_fresh = saw_fresh
            last_focus_changed = changed
            last_state_action = state_action
            if new_meta is not None:
                meta = new_meta
                with self._lock:
                    if gen == self._gen:
                        self._req_meta = dict(new_meta)
            if new_snap is not None:
                cur_ident = self._focus_identity(new_snap, meta)
            if meta.get('zone') in ('map_canvas', 'top_search'):
                level0_back_sent = False
            if changed:
                no_change_streak = 0
                same_state_retries = 0
            else:
                no_change_streak += 1
            return True

        with self._lock:
            if gen == self._gen and not self._closed and not self._suppressed:
                self._suppressed = True
        self._sync_speech_suppressed()
        try:
            while True:
                result = None
                while pulses < self.MAX_PULSES and total_pulses < self.MAX_RETARGET_PULSES:
                    if self._is_aborted(gen, start_human_ns):
                        result = MapZoneSwitchResult('cancelled', target, meta.get('zone'), total_pulses, 'aborted', silent=True, trace=tuple(trace_steps), elapsed_ms=_elapsed_ms())
                        break
                    with self._lock:
                        _apply_retarget_locked()
                    cur = meta.get('zone')
                    sub = meta.get('subzone')
                    if cur == 'popup':
                        result = MapZoneSwitchResult('cancelled', target, cur, total_pulses, 'popup_opened', silent=True, trace=tuple(trace_steps), elapsed_ms=_elapsed_ms())
                        break

                    if cur == target:
                        if (
                            climb_left_top
                            and sub == 'left_level0'
                            and type(meta.get('group_index')) is int
                            and not (meta.get('is_top_group') and meta.get('at_top'))
                            and climb_taps < 12
                            and no_change_streak == 0
                        ):
                            climb_taps += 1
                            if not _send('UI_Up'):
                                break
                            continue
                        result = MapZoneSwitchResult('arrived', target, cur, total_pulses, 'ok', trace=tuple(trace_steps), elapsed_ms=_elapsed_ms())
                        break

                    if cur == 'top_search':
                        # HARD SAFETY INVARIANT: never send UI_Back from top_search.
                        if top_down_taps >= 12 or no_change_streak >= 3 or not last_pulse_fresh:
                            break
                        top_down_taps += 1
                        if not _send('UI_Down'):
                            break
                        continue

                    if cur == 'left_back':
                        # HARD SAFETY INVARIANT: never send UI_Back from left_back; climb onto left_level0 first.
                        if no_change_streak >= 3:
                            break
                        if not _send('UI_Up'):
                            break
                        continue

                    if cur == 'left_menu':
                        if (
                            target == 'right_panel'
                            and sub == 'left_level0'
                            and meta.get('expanded') is not True
                            and meta.get('right_panel_visible')
                            and ('left_menu', 'left_level0', 'UI_Right') not in seen_zone_actions
                        ):
                            if not _send('UI_Right'):
                                break
                            continue
                        if target == 'top_search' and sub == 'left_level0' and meta.get('is_top_group') and meta.get('at_top'):
                            # Direct jump via Content.handleInput UP -> setFocusOnTopPanel (zero UI_Back).
                            if no_change_streak >= 3 or not _send('UI_Up'):
                                break
                            continue
                        # Safe: left_menu subzones consume UI_Back via LHP.handleInput / MBPLC.handleInput.
                        # Never send UI_Right from left_level0 to map_canvas/top_search (Scaleform spatial jump
                        # lands on searchField and ping-pongs).
                        if back_taps >= 3 or not last_pulse_fresh or sub not in ('left_level0', 'left_level1', 'left_subpanel', 'left_other'):
                            break
                        back_taps += 1
                        if not _send('UI_Back'):
                            break
                        if not last_focus_changed or not last_pulse_fresh:
                            break
                        continue

                    if cur == 'right_panel':
                        if target == 'left_menu' and sub == 'right_level0':
                            if no_change_streak >= 3 or not _send('UI_Left'):
                                break
                            continue
                        if target == 'top_search' and sub == 'right_level0' and meta.get('is_top_group') and meta.get('at_top'):
                            if no_change_streak >= 3 or not _send('UI_Up'):
                                break
                            continue
                        # Safe: right_panel subzones consume UI_Back via RHP.handleInput.
                        if back_taps >= 3 or not last_pulse_fresh:
                            break
                        back_taps += 1
                        if not _send('UI_Back'):
                            break
                        if not last_focus_changed or not last_pulse_fresh:
                            break
                        continue

                    if cur == 'map_canvas':
                        # HARD SAFETY INVARIANT: never send UI_Back from map_canvas.
                        if no_change_streak >= 3:
                            break
                        if target == 'top_search':
                            if not _send('UI_Up'):
                                break
                            continue
                        if target == 'left_menu':
                            if not _send('UI_Left'):
                                break
                            continue
                        if target == 'right_panel':
                            if not meta.get('right_panel_visible'):
                                result = MapZoneSwitchResult('unavailable', target, cur, total_pulses, 'right_hidden', trace=tuple(trace_steps), elapsed_ms=_elapsed_ms())
                                break
                            if not _send('UI_Right'):
                                break
                            continue
                    break

                if result is None:
                    if self._is_aborted(gen, start_human_ns):
                        result = MapZoneSwitchResult('cancelled', target, meta.get('zone'), total_pulses, 'aborted', silent=True, trace=tuple(trace_steps), elapsed_ms=_elapsed_ms())
                    elif meta.get('zone') == target:
                        result = MapZoneSwitchResult('arrived', target, target, total_pulses, 'ok', trace=tuple(trace_steps), elapsed_ms=_elapsed_ms())
                    else:
                        result = MapZoneSwitchResult('failed', target, meta.get('zone'), total_pulses, fail_reason, trace=tuple(trace_steps), elapsed_ms=_elapsed_ms())

                with self._cond:
                    if result.status != 'cancelled' and _apply_retarget_locked():
                        continue
                    if gen == self._gen:
                        self._active = False
                        self._desired_target = None
                        self._req_mode = 'zone_switch'
                        self._suppressed = False
                        self._last_status = {
                            'active': False,
                            'last_target': result.target_zone,
                            'last_status': result.status,
                            'landed_zone': result.landed_zone,
                            'pulses': result.pulses,
                            'reason': result.reason,
                            'elapsed_ms': result.elapsed_ms,
                        }
                        deliver_result = True
                    self._cond.notify_all()
                break
        finally:
            if not deliver_result:
                with self._cond:
                    if gen == self._gen:
                        self._active = False
                        self._desired_target = None
                        self._req_mode = 'zone_switch'
                        self._suppressed = False
                        self._cond.notify_all()
            self._sync_speech_suppressed()
        if deliver_result and result is not None:
            self._on_complete(result)
