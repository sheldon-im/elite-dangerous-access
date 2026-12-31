"""UIProvider worker thread loop and active Scaleform UI focus polling."""
from __future__ import annotations

import ctypes
from dataclasses import replace as _dc_replace
import os
import time

from ..product_provider import ProviderStopProof
from native.hubs.build_support import supported_features
from native.hubs.build_support import HUB_BACKED_KINDS, native_data_flow_kinds

from .collector_loader import _root_hub_mod


class _ProviderStopped(RuntimeError):
    """Clean shutdown signal raised by _host() when cancel or host_stop is set."""


class _HostVerificationError(RuntimeError):
    """Fatal host ownership or proof verification failure that must fail closed."""


class _PollLoopState:
    __slots__ = (
        'last_focus_poll',
        'last_focus_epoch',
        'last_focus_press_epoch',
        'last_hud_monitor_poll',
        'last_sc_monitor_poll',
        'last_orbital_monitor_poll',
        'last_orbital_full_attempt',
        'last_docking_monitor_poll',
        'last_cs_monitor_poll',
        'last_collision_monitor_poll',
        'last_radar_monitor_poll',
        'last_onfoot_monitor_poll',
        'last_onfoot_navmesh_poll',
        'last_onfoot_navmesh_zone',
        'last_onfoot_physics_poll',
        'last_onfoot_physics_zone',
        'last_onfoot_physics_fail_mono',
        'last_onfoot_physics_fail_pos',
        'last_onfoot_physics_was_pending',
        'last_native_status_poll',
        'last_ship_state_poll',
        'last_data_flow_poll',
        'last_galmap_monitor_poll',
        'last_universe_poll',
        'last_fss_poll',
        'last_fss_text_poll',
        'last_fss_menu_poll',
    )

    def __init__(self) -> None:
        self.last_focus_poll = 0.0
        self.last_focus_epoch = None
        self.last_focus_press_epoch = None
        self.last_hud_monitor_poll = 0.0
        self.last_sc_monitor_poll = 0.0
        self.last_orbital_monitor_poll = 0.0
        self.last_orbital_full_attempt = 0.0
        self.last_docking_monitor_poll = 0.0
        self.last_cs_monitor_poll = 0.0
        self.last_collision_monitor_poll = 0.0
        self.last_radar_monitor_poll = 0.0
        self.last_onfoot_monitor_poll = 0.0
        self.last_onfoot_navmesh_poll = 0.0
        self.last_onfoot_navmesh_zone = None
        self.last_onfoot_physics_poll = 0.0
        self.last_onfoot_physics_zone = None
        self.last_onfoot_physics_fail_mono = 0.0
        self.last_onfoot_physics_fail_pos = None
        self.last_onfoot_physics_was_pending = False
        self.last_native_status_poll = 0.0
        self.last_ship_state_poll = 0.0
        self.last_data_flow_poll = 0.0
        self.last_galmap_monitor_poll = 0.0
        self.last_universe_poll = 0.0
        self.last_fss_poll = 0.0
        self.last_fss_text_poll = 0.0
        self.last_fss_menu_poll = 0.0


class PollingMixin:
    def _run(self) -> None:
        reader = None
        loop_state = _PollLoopState()
        last_outfitting_root_poll = 0.0
        last_ui_root_class: str | None = None
        last_ui_root_fail_class: str | None = None
        last_ui_root_fail_mono = 0.0
        error_streak = 0
        last_error_recorded: str | None = None
        from native.hubs.scaleform.models import UIReadAborted as ui_read_aborted
        winmm_timer = None
        if os.name == 'nt':
            try:
                _winmm = ctypes.WinDLL('winmm')
                if _winmm.timeBeginPeriod(1) == 0:
                    winmm_timer = _winmm
            except Exception:
                winmm_timer = None
        try:
            self._host()
            reader = self._reader_factory(self.project)
            with self._lock:
                self._reader = reader
            while not self._cancel.is_set() and (self._host_stop is None or not self._host_stop.is_set()):
                try:
                    self._host()
                    fg_ns = (
                        True
                        if self._input_gate is None
                        else self._input_gate.is_foreground_active()
                    )
                    if self._poll_native_status_and_requests(reader, loop_state, fg_ns):
                        continue
                    with self._lock:
                        self._sync_input_locked()
                        paused = self._paused_for_dashboard
                        monitor_cfg = {
                            'input_epoch': self._input_epoch_seen,
                            'gui_focus': self._gui_focus,
                            'compass_streaming': self._compass_streaming,
                            'compass_cb': self._compass_callback,
                            'hud_monitor': self._hud_monitor_enabled,
                            'hud_monitor_cb': self._hud_monitor_callback,
                            'hud_monitor_iv': self._hud_monitor_interval_s,
                            'hud_monitor_topic': self._hud_monitor_topic,
                            'sc_monitor': self._sc_monitor_enabled,
                            'sc_monitor_cb': self._sc_monitor_callback,
                            'sc_monitor_iv': self._sc_monitor_interval_s,
                            'sc_last_idx': self._sc_last_log_index,
                            'orbital_monitor': self._orbital_monitor_enabled,
                            'orbital_monitor_cb': self._orbital_monitor_callback,
                            'orbital_monitor_iv': self._orbital_monitor_interval_s,
                            'docking_monitor': self._docking_monitor_enabled,
                            'docking_monitor_cb': self._docking_monitor_callback,
                            'docking_monitor_iv': self._docking_monitor_interval_s,
                            'cs_monitor': self._cs_monitor_enabled,
                            'cs_monitor_cb': self._cs_monitor_callback,
                            'cs_monitor_iv': self._cs_monitor_interval_s,
                            'cs_monitor_read_combat': self._cs_monitor_read_combat,
                            'collision_monitor': self._collision_monitor_enabled,
                            'collision_monitor_cb': self._collision_monitor_callback,
                            'collision_monitor_iv': self._collision_monitor_interval_s,
                            'radar_monitor': self._radar_monitor_enabled,
                            'radar_monitor_cb': self._radar_monitor_callback,
                            'radar_monitor_iv': self._radar_monitor_interval_s,
                            'onfoot_monitor': getattr(self, '_onfoot_monitor_enabled', False),
                            'onfoot_monitor_cb': getattr(self, '_onfoot_monitor_callback', None),
                            'onfoot_monitor_iv': getattr(self, '_onfoot_monitor_interval_s', 0.24),
                        }
                        self._wake.clear()
                    if paused:
                        self._wait_paused(0.2)
                        continue
                    poll_fss = getattr(self, '_poll_fss', None)
                    if callable(poll_fss) and poll_fss(reader, loop_state, monitor_cfg['gui_focus'], fg_ns):
                        continue
                    if self._poll_cockpit_monitors(reader, loop_state, monitor_cfg, fg_ns):
                        continue
                    input_epoch = monitor_cfg['input_epoch']
                    compass_streaming = monitor_cfg['compass_streaming']
                    with self._lock:
                        gui_focus = self._gui_focus
                        gui_focus_epoch = self._gui_focus_epoch
                        cold_start_ui = not self._cockpit_ui_absent_confirmed
                        onfoot_ui_hold = bool(
                            getattr(self, '_onfoot_monitor_enabled', False)
                            and self._gui_focus is None
                        )
                    active_ui_mode = (
                        self._input_gate is not None
                        and (self.has_active_ui_context() or cold_start_ui or onfoot_ui_hold)
                        and hasattr(self._input_gate, 'can_observe_ui')
                    )
                    ui_press_epoch = None
                    if active_ui_mode:
                        if not self._input_gate.can_observe_ui():
                            self._wait_unobservable(0.20)
                            gstate = self._input_gate.status()
                            if (gstate['stopped'] or gstate['error'] is not None) and not (
                                    self._cancel.is_set()
                                    or (self._host_stop is not None and self._host_stop.is_set())):
                                self._wake.wait(0.05)
                            continue
                        ui_press_epoch = self._input_gate.ui_press_epoch()
                        started_ns = self._input_gate.clock_ns()
                        stamp = self._input_gate.ui_stamp(self._context, self._owned_handle, started_ns)
                        if not self._input_gate.ui_current(stamp):
                            self._wait_slice(input_epoch, 0.005, ui_press_epoch=ui_press_epoch)
                            continue
                        abort_fn = lambda _s=stamp, _ge=gui_focus_epoch: (
                            self._cancel.is_set()
                            or (self._host_stop is not None and self._host_stop.is_set())
                            or self._gui_focus_epoch != _ge
                            or not self._input_gate.ui_current(_s)
                        )
                    else:
                        if self._input_gate is not None and not self._input_gate.can_observe():
                            self._wait_unobservable(0.20)
                            gstate = self._input_gate.status()
                            if (gstate['stopped'] or gstate['error'] is not None) and not (
                                    self._cancel.is_set()
                                    or (self._host_stop is not None and self._host_stop.is_set())):
                                self._wake.wait(0.05)
                            continue
                        started_ns = (
                            time.perf_counter_ns()
                            if self._input_gate is None
                            else self._input_gate.clock_ns()
                        )
                        stamp = (
                            None
                            if self._input_gate is None
                            else self._input_gate.stamp(self._context, self._owned_handle, started_ns)
                        )
                        if self._input_gate is not None and not self._input_gate.current(stamp):
                            self._wait_slice(input_epoch, 0.005)
                            continue
                        if self._input_gate is None:
                            abort_fn = lambda _ge=gui_focus_epoch: (
                                self._cancel.is_set()
                                or (self._host_stop is not None and self._host_stop.is_set())
                                or self._gui_focus_epoch != _ge
                            )
                        else:
                            abort_fn = lambda _s=stamp, _ge=gui_focus_epoch: (
                                self._cancel.is_set()
                                or (self._host_stop is not None and self._host_stop.is_set())
                                or self._gui_focus_epoch != _ge
                                or not self._input_gate.current(_s)
                            )
                    with self._lock:
                        self._focus_read_count += 1
                    try:
                        try:
                            outcome = reader.read_focus(
                                self._context, gui_focus=gui_focus, should_abort=abort_fn,
                            )
                        except TypeError:
                            outcome = reader.read_focus(self._context, gui_focus=gui_focus)
                    except ui_read_aborted:
                        # Newer input or GuiFocus change arrived mid-read: restart immediately with 0ms sleep.
                        continue
                    error_streak = 0
                    last_error_recorded = None
                    self._host()
                    keys_held_ui = (
                        active_ui_mode
                        and self._input_gate is not None
                        and bool(self._input_gate.status().get('keys_held'))
                    )
                    if outcome is not None:
                        snapshot, completed_ns = outcome
                        ds_ctx = getattr(snapshot, 'ds_context', None)
                        if ds_ctx and not (getattr(snapshot, 'texts', ()) or ()):
                            resolve_fn = getattr(reader, 'resolve_ds_context_label', None)
                            resolved_ds = ()
                            if callable(resolve_fn):
                                try:
                                    resolved_ds = tuple(resolve_fn(
                                        self._context, ds_ctx,
                                        root_class=getattr(snapshot, 'root_class', None),
                                    ) or ())
                                except Exception:
                                    resolved_ds = ()
                            if resolved_ds:
                                outcome = (_dc_replace(snapshot, texts=resolved_ds), completed_ns)
                            elif (
                                not getattr(snapshot, 'companion_texts', ())
                                and not getattr(snapshot, 'is_text_input', False)
                                and not getattr(snapshot, 'is_wait_state', False)
                            ):
                                from native.hubs.scaleform import _control_fallback_label
                                has_fb = _control_fallback_label(
                                    getattr(snapshot, 'control_name', None),
                                    root_class=getattr(snapshot, 'root_class', None),
                                    section_name=getattr(snapshot, 'section_name', None),
                                ) is not None
                                desc = getattr(snapshot, 'description', None)
                                if not has_fb and desc:
                                    outcome = (_dc_replace(snapshot, texts=(desc,), description=None), completed_ns)
                                elif not has_fb:
                                    outcome = None
                    if outcome is not None:
                        snapshot, completed_ns = outcome
                        screen_kind = getattr(snapshot, 'screen_kind', None)
                        transient_empty_section = (
                            screen_kind == 'cockpit_panel'
                            and getattr(snapshot, 'control_name', None) is None
                            and getattr(snapshot, 'control_class', None) == getattr(snapshot, 'root_class', None)
                        )
                        transient_map_hydrate = (
                            screen_kind == 'map_ui'
                            and bool(getattr(snapshot, 'is_wait_state', False))
                            and not (getattr(snapshot, 'texts', ()) or ())
                        )
                        if transient_empty_section or transient_map_hydrate:
                            max_defers = 8 if transient_map_hydrate else self.EMPTY_SECTION_MAX_DEFERS
                            with self._lock:
                                if self._gui_focus_epoch != gui_focus_epoch:
                                    continue
                                defer_key = (input_epoch, gui_focus_epoch)
                                if self._empty_defer_key != defer_key:
                                    self._empty_defer_key = defer_key
                                    self._empty_defer_count = 0
                                if self._empty_defer_count < max_defers:
                                    if self._settle_retries > 0:
                                        self._settle_retries -= 1
                                    self._empty_defer_count += 1
                                    settle_wait = max(self.SETTLE_POLL_SECONDS, 0.025)
                                    defer_empty = True
                                else:
                                    defer_empty = False
                            if defer_empty:
                                self._wait_slice(input_epoch, settle_wait, ui_press_epoch=ui_press_epoch)
                                continue
                        snap_root_cls = getattr(snapshot, 'root_class', None)
                        if snap_root_cls != 'Outfitting3App':
                            with self._lock:
                                self._outfitting_header_announced = False
                                self._last_outfitting_header_text = None
                        _DATASTORE_UI_APPS = (
                            'Outfitting3App',
                            'MissionBoardApp',
                            'StationMenu2App',
                            'MapUIApp',
                            'RolePanel3App',
                            'CockpitRolePanelApp',
                            'CodexApp',
                            'PowerplayPledgeApp',
                            'NewsApp',
                            'HumanoidDialogueApp',
                        )
                        _POWERPLAY_UI_APPS = ('PowerplayPledgeApp',)
                        ran_pre_refresh = False
                        is_ds_app = snap_root_cls in _DATASTORE_UI_APPS
                        is_generic_ui = (
                            not is_ds_app
                            and getattr(snapshot, 'screen_kind', None) == 'generic_ui'
                        )
                        if is_ds_app or is_generic_ui:
                            now_root = time.monotonic()
                            root_fn = getattr(reader, 'read_ui_root_snapshot', None)
                            outf_fn = getattr(reader, 'read_outfitting_root', None)
                            with self._lock:
                                cur_prev_obs = self._prev_announced if self._prev_announced is not None else self._current_snapshot
                                cur_ui_root_cached = self._last_ui_root_snapshot
                                same_announced_sig = (
                                    self._announced_sig is not None
                                    and snapshot.signature == self._announced_sig
                                    and (snap_root_cls != 'Outfitting3App' or self._outfitting_header_announced)
                                )
                                can_publish_pre = (
                                    not self._cancel.is_set()
                                    and (self._host_stop is None or not self._host_stop.is_set())
                                    and not self._paused_for_dashboard
                                    and not getattr(self, '_focus_speech_suppressed', False)
                                    and self._input_allows_locked(stamp)
                                    and gui_focus_epoch == self._gui_focus_epoch
                                    and not (
                                        self._gui_focus is None
                                        and getattr(snapshot, 'screen_kind', None) == 'cockpit_panel'
                                    )
                                )
                            same_class_fail_throttled = (
                                last_ui_root_fail_class == snap_root_cls
                                and (now_root - last_ui_root_fail_mono) < 0.25
                            )
                            map_meta_pre = getattr(snapshot, 'map_focus_meta', None)
                            map_needs_ui_root = (
                                snap_root_cls != 'MapUIApp'
                                or not isinstance(map_meta_pre, dict)
                                or getattr(snapshot, 'control_name', None) == 'map_selection'
                                or (
                                    map_meta_pre.get('zone') == 'right_panel'
                                    and map_meta_pre.get('subzone') == 'right_subpanel'
                                )
                            )
                            pre_refresh = (
                                can_publish_pre
                                and map_needs_ui_root
                                and not same_announced_sig
                                and not same_class_fail_throttled
                                and (
                                    snap_root_cls != last_ui_root_class
                                    or cur_ui_root_cached is None
                                    or (
                                        is_ds_app
                                        and self._needs_intra_screen_ui_root_refresh(
                                            snap_root_cls,
                                            snapshot,
                                            cur_prev_obs,
                                            cur_ui_root_cached,
                                            elapsed_since_poll=(now_root - last_outfitting_root_poll),
                                        )
                                    )
                                )
                            )
                            if pre_refresh and callable(root_fn):
                                ran_pre_refresh = True
                                want_pp = snap_root_cls in _POWERPLAY_UI_APPS
                                try:
                                    try:
                                        rres = root_fn(
                                            self._context,
                                            include_outfitting=(snap_root_cls == 'Outfitting3App'),
                                            include_outfitting_items=False,
                                            include_mission_board=(snap_root_cls == 'MissionBoardApp'),
                                            include_role_panel=(snap_root_cls in ('RolePanel3App', 'CockpitRolePanelApp')),
                                            include_station_menu=(snap_root_cls == 'StationMenu2App'),
                                            include_external_panel=False,
                                            include_map_ui=(snap_root_cls == 'MapUIApp'),
                                            include_codex=(snap_root_cls == 'CodexApp'),
                                            include_main_menu=False,
                                            include_powerplay=want_pp,
                                            include_humanoid=(snap_root_cls == 'HumanoidDialogueApp'),
                                            include_player_data=False,
                                            include_audio_player=(snap_root_cls == 'NewsApp'),
                                            include_extra_contexts=is_generic_ui,
                                            max_attempts=1,
                                            timeout_ms=(
                                                450
                                                if snap_root_cls == 'MapUIApp'
                                                else (600 if is_generic_ui else 800)
                                            ),
                                        )
                                    except TypeError:
                                        rres = root_fn(self._context)
                                    if rres is not None:
                                        rsnap, rns = rres
                                        last_ui_root_class = snap_root_cls
                                        last_ui_root_fail_class = None
                                        last_ui_root_fail_mono = 0.0
                                        with self._lock:
                                            self._last_ui_root_snapshot = rsnap
                                            self._last_ui_root_ns = rns
                                            self._last_ui_root_class = snap_root_cls
                                            self._last_ui_root_is_full = False
                                            self._ui_root_read_seq += 1
                                            self._ui_root_last_error = None
                                            if getattr(rsnap, 'outfitting', None) is not None:
                                                self._last_outfitting_root = rsnap.outfitting
                                                self._last_outfitting_root_ns = rns
                                                self._outfitting_root_read_seq += 1
                                    else:
                                        last_ui_root_fail_class = snap_root_cls
                                        last_ui_root_fail_mono = time.monotonic()
                                except Exception as exc:
                                    last_ui_root_fail_class = snap_root_cls
                                    last_ui_root_fail_mono = time.monotonic()
                                    err_str = f'{type(exc).__name__}: {exc}'
                                    with self._lock:
                                        if self._ui_root_last_error != err_str:
                                            self._ui_root_last_error = err_str
                                            self._record('ui_root_error', where='pre_refresh', root_class=snap_root_cls, error=err_str)
                                finally:
                                    last_outfitting_root_poll = time.monotonic()
                            elif pre_refresh and snap_root_cls == 'Outfitting3App' and callable(outf_fn):
                                ran_pre_refresh = True
                                try:
                                    ores = outf_fn(self._context)
                                    if ores is not None:
                                        oview, ons = ores
                                        last_ui_root_class = snap_root_cls
                                        last_ui_root_fail_class = None
                                        last_ui_root_fail_mono = 0.0
                                        with self._lock:
                                            self._last_outfitting_root = oview
                                            self._last_outfitting_root_ns = ons
                                            self._last_ui_root_class = snap_root_cls
                                            self._outfitting_root_read_seq += 1
                                    else:
                                        last_ui_root_fail_class = snap_root_cls
                                        last_ui_root_fail_mono = time.monotonic()
                                except Exception:
                                    last_ui_root_fail_class = snap_root_cls
                                    last_ui_root_fail_mono = time.monotonic()
                                finally:
                                    last_outfitting_root_poll = time.monotonic()
                        else:
                            last_ui_root_class = snap_root_cls
                        publish_ns = time.monotonic_ns() if ran_pre_refresh else completed_ns
                        changed = self._publish(snapshot, publish_ns, stamp, gui_focus_epoch=gui_focus_epoch)
                        if not changed and snap_root_cls == 'Outfitting3App':
                            with self._lock:
                                hdr_already = self._outfitting_header_announced
                                cur_ui_root = self._last_ui_root_snapshot
                                cur_ui_ns = self._last_ui_root_ns
                            cur_outf = getattr(cur_ui_root, 'outfitting', None) if (not hdr_already and cur_ui_root is not None) else None
                            if (cur_outf is not None
                                    and cur_ui_ns is not None
                                    and abs(completed_ns - cur_ui_ns) <= 3_000_000_000
                                    and (cur_outf.ship_name or cur_outf.credits_balance > 0)):
                                try:
                                    hdr_txt = _root_hub_mod().format_outfitting_header(cur_outf)
                                except Exception:
                                    hdr_txt = ''
                                if hdr_txt and self._publish_async_ui_root_header(
                                    snapshot, completed_ns, stamp, hdr_txt, gui_focus_epoch=gui_focus_epoch,
                                ):
                                    with self._lock:
                                        if self._gui_focus_epoch == gui_focus_epoch:
                                            self._outfitting_header_announced = True
                                            self._last_outfitting_header_text = hdr_txt
                        with self._lock:
                            self._focus_poll_seq = getattr(self, '_focus_poll_seq', 0) + 1
                            self._focus_refresh_requested = False
                            done_ev = getattr(self, '_focus_refresh_done', None)
                            if done_ev is not None:
                                done_ev.set()
                            if self._gui_focus_epoch != gui_focus_epoch:
                                continue
                            self._absent_streak = 0
                            self._cockpit_ui_absent_confirmed = False
                            if changed:
                                self._settle_retries = 0
                                delay = self.HELD_SCROLL_POLL_SECONDS if keys_held_ui else self.IDLE_POLL_SECONDS
                            elif self._transition_confirm_pending:
                                delay = self.SUBMENU_TRANSITION_POLL_SECONDS
                            elif self._settle_retries > 0:
                                # Game may finish animating a W/S focus change across several frames
                                # after keydown/keyup; re-check quickly before dropping to idle poll.
                                self._settle_retries -= 1
                                delay = self.SETTLE_POLL_SECONDS
                            elif keys_held_ui:
                                delay = self.HELD_SCROLL_POLL_SECONDS
                            else:
                                delay = self.IDLE_POLL_SECONDS
                            if (
                                getattr(self, '_galmap_monitor_enabled', False)
                                and not self._paused_for_dashboard
                                and self._gui_focus == 6
                                and getattr(self, '_on_map_canvas', False)
                            ):
                                gm_rem = self._galmap_monitor_interval_s - (time.monotonic() - loop_state.last_galmap_monitor_poll)
                                delay = min(delay, max(0.02, gm_rem))
                        self._wait_slice(input_epoch, delay, ui_press_epoch=ui_press_epoch)
                    else:
                        with self._lock:
                            self._focus_poll_seq = getattr(self, '_focus_poll_seq', 0) + 1
                            self._focus_refresh_requested = False
                            done_ev = getattr(self, '_focus_refresh_done', None)
                            if done_ev is not None:
                                done_ev.set()
                            if self._gui_focus_epoch != gui_focus_epoch:
                                continue
                            self._absent_streak += 1
                            self._cockpit_ui_absent_confirmed = True
                            # Preserve announcement history across brief 1-2 frame
                            # animation gaps so we don't repeat panel headers or items.
                            self._clear_live_locked(keep_history=(self._absent_streak < 3))
                            if self._absent_streak >= 3:
                                last_ui_root_class = None
                                last_ui_root_fail_class = None
                                last_ui_root_fail_mono = 0.0
                                self._last_ui_root_class = None
                            self._reason = self._last_observed_reason = 'no_active_ui'
                            if self._settle_retries > 0:
                                self._settle_retries -= 1
                                delay = self.SETTLE_POLL_SECONDS
                            elif compass_streaming and gui_focus is None:
                                delay = self.COMPASS_POLL_SECONDS
                            elif monitor_cfg.get('onfoot_monitor') and gui_focus is None:
                                delay = min(self.ABSENT_POLL_SECONDS, float(monitor_cfg.get('onfoot_monitor_iv', 0.12)))
                            else:
                                delay = self.ABSENT_POLL_SECONDS
                            if (
                                getattr(self, '_galmap_monitor_enabled', False)
                                and not self._paused_for_dashboard
                                and self._gui_focus == 6
                                and getattr(self, '_on_map_canvas', False)
                            ):
                                gm_rem = self._galmap_monitor_interval_s - (time.monotonic() - loop_state.last_galmap_monitor_poll)
                                delay = min(delay, max(0.02, gm_rem))
                        self._wait_slice(input_epoch, delay, ui_press_epoch=ui_press_epoch)
                except (_ProviderStopped, _HostVerificationError):
                    raise
                except Exception as error:
                    error_streak += 1
                    err_text = str(error)
                    if 'scaleform_ui_handler_identity_mismatch' in err_text:
                        reason = 'ui_build_unsupported'
                        # A build without menu offsets fails this check before any memory
                        # read, on every try. When another memory reader works on the build,
                        # retry at the cockpit cadence so the docking, radar and collision
                        # monitors and the DataFlowHub poll at the top of the loop are not
                        # held for 5 s. With nothing to read, keep the quiet 5 s back-off.
                        build_id = getattr(self._context, 'build_id', None)
                        supported = supported_features(build_id)
                        other_memory = bool(supported - {'menus', 'live_data'}) or bool(
                            native_data_flow_kinds(build_id) & HUB_BACKED_KINDS
                        )
                        fast_retry = 'menus' not in supported and other_memory
                        retry_delay = self.ABSENT_POLL_SECONDS if fast_retry else 5.0
                    elif isinstance(error, PermissionError) or 'open_process_failed' in err_text:
                        reason = 'ui_access_denied'
                        retry_delay = 5.0
                    elif isinstance(error, FileNotFoundError):
                        reason = 'ui_read_retry'
                        retry_delay = min(5.0, 0.5 * (2 ** min(error_streak - 1, 3)))
                    else:
                        reason = 'ui_read_retry'
                        retry_delay = (0.008, 0.02, 0.05, 0.15, 0.5)[min(error_streak - 1, 4)]
                    err_sig = f'{reason}:{type(error).__name__}:{err_text[:160]}'
                    with self._lock:
                        self._focus_refresh_requested = False
                        done_ev = getattr(self, '_focus_refresh_done', None)
                        if done_ev is not None:
                            done_ev.set()
                        self._clear_live_locked(keep_history=True)
                        if reason == 'ui_read_retry' and error_streak <= 3:
                            self._settle_retries = max(self._settle_retries, 3)
                        else:
                            self._settle_retries = 0
                        self._reason = self._last_observed_reason = reason
                        self._error_type = type(error).__name__
                        if last_error_recorded != err_sig:
                            last_error_recorded = err_sig
                            self._record(
                                'ui_read_error',
                                reason=reason,
                                error_type=type(error).__name__,
                                error=err_text[:240],
                            )
                        retry_epoch = self._input_epoch_seen
                    if reason in ('ui_build_unsupported', 'ui_access_denied'):
                        self._wait_backoff(retry_delay)
                    else:
                        self._wait_slice(retry_epoch, retry_delay)
        except _ProviderStopped:
            pass
        except Exception as error:
            cause = (
                error.__cause__
                if isinstance(error, _HostVerificationError) and error.__cause__ is not None
                else error
            )
            with self._lock:
                self._reason = self._last_observed_reason = 'ui_provider_unavailable'
                self._error_type = (
                    'RuntimeError'
                    if isinstance(cause, _HostVerificationError)
                    else type(cause).__name__
                )
        finally:
            if winmm_timer is not None:
                try:
                    winmm_timer.timeEndPeriod(1)
                except Exception:
                    pass
            if reader is not None:
                try:
                    proof = reader.close()
                except Exception as error:
                    proof = ProviderStopProof(detail='ui_provider_close_' + type(error).__name__)
            else:
                proof = ProviderStopProof(
                    no_attach_verified=True,
                    recovery_required=False,
                    detail='ui_provider_not_opened',
                )
            with self._lock:
                self._reader = None if proof.complete else reader
                self._clear_live_locked(keep_history=False)
                self._proof = proof
                if self._cancel.is_set() or (self._host_stop is not None and self._host_stop.is_set()):
                    self._reason = 'stopped'

