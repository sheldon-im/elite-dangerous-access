"""Official-state to dashboard, compass, interdiction, and post-jump synchronization."""
from __future__ import annotations

import time

from ..i18n import pick
from ..post_jump_avoidance_helpers import is_native_post_jump_supercruise_ready
from ..state_catalog import state_entry_is_valid, state_entry_primary_invalidated
from ..ui import UIProvider
from ..ui.fss_polling import FSS_GUI_FOCUS
from ..windows import foreground_pid
from .native_data_readers import is_transient_zero_status_dict


class DashboardSyncMixin:
    """Mixin synchronizing official Status/Journal state into dashboard and flight assists."""

    _PENDING_FSD_ARRIVAL_TTL_S: float = 8.0

    def _is_game_foreground(self) -> bool:
        """Return True when the retained game process currently holds foreground focus."""
        if self.input_observer is not None:
            return bool(self.input_observer.gate.is_foreground_active())
        game_info = self.state.get('game')
        return isinstance(game_info, dict) and foreground_pid() == game_info.get('pid')

    def _sync_dashboard_context(self):
        if self.dashboard_gate is None or self.engine is None:
            return
        rev = self._engine_catalog_revision()
        dash_open = self.dashboard_gate.is_open
        is_fg = self._is_game_foreground()
        beacon_status = self.spatial_beacon.status() if self.spatial_beacon is not None else None
        beacon_err = beacon_status.get('backend_error') if isinstance(beacon_status, dict) else None
        beacon_err_pending = bool(beacon_err and not self._beacon_error_announced)
        horizon_status = self.horizon_beacon.status() if self.horizon_beacon is not None else None
        horizon_err = horizon_status.get('backend_error') if isinstance(horizon_status, dict) else None
        horizon_err_pending = bool(horizon_err and not self._horizon_error_announced)
        dock_beacon_chk = getattr(self, 'docking_beacon', None)
        dock_status_chk = dock_beacon_chk.status() if dock_beacon_chk is not None else None
        dock_err_chk = dock_status_chk.get('backend_error') if isinstance(dock_status_chk, dict) else None
        docking_err_pending = bool(dock_err_chk and not bool(getattr(self, '_docking_error_announced', False)))
        prox_beacon_chk = getattr(self, 'proximity_beacon', None)
        prox_status_chk = prox_beacon_chk.status() if prox_beacon_chk is not None else None
        prox_err_chk = prox_status_chk.get('backend_error') if isinstance(prox_status_chk, dict) else None
        prox_spoken_chk = (
            bool(getattr(self, '_proximity_error_announced', False))
            and getattr(self, '_proximity_error_spoken_beacon', None) is prox_beacon_chk
        )
        proximity_err_pending = bool(prox_err_chk and not prox_spoken_chk)
        combat_audio_chk = getattr(self, 'combat_audio', None)
        combat_audio_st = combat_audio_chk.status() if combat_audio_chk is not None else None
        combat_audio_err = combat_audio_st.get('backend_error') if isinstance(combat_audio_st, dict) else None
        combat_audio_err_pending = bool(
            combat_audio_err and not bool(getattr(self, '_combat_audio_error_announced', False))
        )
        ms_chk = getattr(self, 'mining_sonar', None)
        ms_err = (ms_chk.status().get('backend_error') if ms_chk is not None else None)
        mining_err_pending = bool(ms_err and not bool(getattr(self, '_mining_sonar_error_announced', False)))
        align_enabled = bool(self.compass_align is not None and self.compass_align.status().get('enabled'))
        compass_streaming = bool(
            self._escape_align_active
            or self._escape_probe_active
            or self._scoop_auto_beacon_active
            or self._interdiction_auto_beacon_active
            or getattr(self, '_seamless_beacon_auto_active', False)
            or (self.spatial_beacon is not None and self.spatial_beacon.enabled)
            or align_enabled
            or getattr(self.provider, '_compass_streaming', False)
        )
        fsd_charging_active = self._fsd_charge_started_mono is not None
        post_jump_active = bool(self.post_jump_avoidance is not None and self.post_jump_avoidance.active)
        ui_text_input = bool(
            self.provider is not None
            and callable(getattr(self.provider, 'in_text_input', None))
            and self.provider.in_text_input()
        )
        bindings_fp = self._bindings_fingerprint()
        frontend_blocked = (
            bool(self._provider_frontend_blocked())
            if callable(getattr(self, '_provider_frontend_blocked', None))
            else False
        )
        if callable(getattr(self, '_peek_cached_in_game_cockpit', None)):
            in_game_key = bool(self._peek_cached_in_game_cockpit(rev=rev, frontend_blocked=frontend_blocked))
        else:
            in_game_key = bool(
                not getattr(self.engine, '_official_stream_ended', False)
                and getattr(self.engine, 'session_active', True)
                and not getattr(self, '_awaiting_cockpit_location', False)
                and not getattr(self, '_ship_destroyed', False)
                and not frontend_blocked
                and getattr(self, '_was_in_game_cockpit', True)
            )
        stream_ended = bool(
            getattr(self.engine, '_official_stream_ended', False)
            or not getattr(self.engine, 'session_active', True)
        )
        if not stream_ended:
            self._shutdown_teardown_done = False
        shutdown_teardown_pending = bool(
            stream_ended and not getattr(self, '_shutdown_teardown_done', False)
        )
        docking_granted = bool(getattr(self, '_docking_granted_active', False))
        docking_pad_live = bool(getattr(self, '_docking_pad_live', False))
        docking_mon_active = bool(getattr(self, '_docking_monitor_active', False))
        sync_key = self._build_dashboard_sync_key(
            rev=rev,
            dash_open=dash_open,
            is_fg=is_fg,
            compass_streaming=compass_streaming,
            post_jump_active=post_jump_active,
            ui_text_input=ui_text_input,
            bindings_fp=bindings_fp,
            in_game=in_game_key,
            frontend_blocked=frontend_blocked,
        )
        pre_rad_h, _pre_a, pre_rad_tgt_ship, _pre_th = self._radar_combat_flags()
        hud_topic_upgrade_needed = bool(
            in_game_key and (pre_rad_h or pre_rad_tgt_ship) and getattr(self, '_hud_monitor_topic', None) != 'all'
        )
        if (rev is not None and not fsd_charging_active
                and not post_jump_active and not self._prev_fsd_jump_flag
                and not getattr(self, '_hyperspace_jump_in_progress', False)
                and self._pending_fsd_jump_arrival is None
                and not beacon_err_pending and not horizon_err_pending
                and not docking_err_pending and not proximity_err_pending
                and not combat_audio_err_pending and not mining_err_pending
                and not hud_topic_upgrade_needed
                and not shutdown_teardown_pending
                and sync_key == self._last_dashboard_sync_key):
            sync_mfg = getattr(self, '_sync_map_focus_guard_fast', None)
            if callable(sync_mfg):
                sync_mfg(in_game_now=in_game_key, is_fg=is_fg, dash_open=dash_open)
            return
        if horizon_err:
            self._horizon_beacon_enabled = False
            if not self._horizon_error_announced:
                self._horizon_error_announced = True
                err_text = pick(
                    '수평 유도음 오디오를 시작할 수 없습니다.',
                    'Could not start horizon audio beacon.',
                )
                self.deliver([self.engine.make_message(
                    err_text, 55, f'hud:horizon_beacon_error:{time.monotonic_ns()}', scope='dashboard',
                )])
                self.record('system', 'horizon_beacon_error', {
                    'backend_error': horizon_err,
                    'text': err_text,
                })
        if beacon_err:
            self._manual_beacon_enabled = False
            self._seamless_beacon_auto_active = False
            self._last_beacon_mode_decision = None
            self._last_crosshair_locked = False
            if self.spatial_beacon is not None and hasattr(self.spatial_beacon, 'set_combat_state'):
                self.spatial_beacon.set_combat_state(pursuit=False, yield_to_crosshair=False)
            self._scoop_auto_beacon_active = False
            if callable(getattr(self, '_reset_turn_countdown', None)):
                self._reset_turn_countdown(drain_speech=True)
            self._scoop_auto_suppressed = True
            self._interdiction_auto_beacon_active = False
            if align_enabled and self.compass_align is not None:
                self.compass_align.set_enabled(False)
            if combat_audio_chk is not None:
                combat_audio_chk.set_enabled(False)
                combat_audio_chk.update_crosshair(None)
                combat_audio_chk.update_hostiles(())
            if (isinstance(self.provider, UIProvider)
                    and getattr(self.provider, '_compass_streaming', False)
                    and not self._escape_align_active):
                self.provider.set_compass_streaming(False)
            if not self._beacon_error_announced:
                self._beacon_error_announced = True
                err_text = pick(
                    '3D 나침반 비콘 오디오를 시작할 수 없습니다.',
                    'Could not start 3D compass beacon audio.',
                )
                self.deliver([self.engine.make_message(
                    err_text, 55, f'hud:compass_beacon_error:{time.monotonic_ns()}', scope='dashboard',
                )])
                self.record('system', 'spatial_beacon_error', {
                    'backend_error': beacon_err,
                    'text': err_text,
                })
        if combat_audio_err:
            if combat_audio_chk is not None:
                combat_audio_chk.set_enabled(False)
            if not bool(getattr(self, '_combat_audio_error_announced', False)):
                self._combat_audio_error_announced = True
                err_text = pick(
                    '전투 오디오 조준선을 시작할 수 없습니다. 3D 추격 비콘으로 대체합니다.',
                    'Could not start combat audio crosshair; falling back to 3D pursuit beacon.',
                )
                self.deliver([self.engine.make_message(
                    err_text, 55, f'hud:combat_audio_error:{time.monotonic_ns()}', scope='dashboard',
                )])
                self.record('system', 'combat_audio_error', {
                    'backend_error': combat_audio_err,
                    'text': err_text,
                })
        ctx_val = self._read_valid_state('context.vehicle')
        vehicle_ctx = ctx_val if isinstance(ctx_val, str) else None
        if callable(getattr(self, '_is_in_game_cockpit', None)):
            in_game = bool(self._is_in_game_cockpit())
        else:
            in_game = bool(
                vehicle_ctx in ('ship', 'srv', 'fighter')
                and not getattr(self.engine, '_official_stream_ended', False)
                and getattr(self.engine, 'session_active', True)
                and not getattr(self, '_awaiting_cockpit_location', False)
                and not getattr(self, '_ship_destroyed', False)
                and not frontend_blocked
            )
        if callable(getattr(self, '_store_in_game_sync_cache', None)):
            self._store_in_game_sync_cache(rev=rev, frontend_blocked=frontend_blocked, in_game=in_game)
        effective_vehicle = vehicle_ctx
        if in_game and effective_vehicle is None and callable(getattr(self, '_last_known_vehicle_context', None)):
            effective_vehicle = self._last_known_vehicle_context()
        # Status.json only rewrites when GuiFocus/Flags/Fuel change, not on W/S
        # movement inside a panel. StateCatalog marks entries 'last_known' after
        # 5s; retain the last non-invalidated GuiFocus across that TTL.
        gui_val = self._read_valid_state('navigation.gui_focus')
        gui_focus = gui_val if type(gui_val) is int else None
        self._last_synced_gui_focus = gui_focus
        toggle_vk, require_alt = self._resolve_toggle_binding(vehicle_ctx)
        self._check_odyssey_on_foot_warning(vehicle_ctx or '')
        # Never intercept '/' or Left Alt HUD hotkeys outside cockpit, in Comms (3), or text inputs.
        # On Galaxy Map (GuiFocus=6 outside text inputs), activate Galaxy Map keyboard navigation.
        gate_obj = self.dashboard_gate
        gm_fn = getattr(self, '_resolve_galaxy_map_gate_flags', None)
        gm_on, gm_sel = gm_fn(in_game=in_game, gui_focus=gui_focus, ui_text_input=ui_text_input) if callable(gm_fn) else (False, False)
        gate_cfg = (toggle_vk, bool(require_alt), bool(gui_focus in (3, 6) or ui_text_input), bool(not in_game), gm_on, gm_sel)
        sync_changed = (rev is None or sync_key != self._last_dashboard_sync_key)
        gate_changed = (getattr(self, '_last_dashboard_gate_cfg_gate', None) is not gate_obj or getattr(self, '_last_dashboard_gate_cfg', None) != gate_cfg)
        if sync_changed or gate_changed:
            gate_obj.configure(toggle_vk=gate_cfg[0], require_alt=gate_cfg[1], text_input_blocked=gate_cfg[2], in_game_blocked=gate_cfg[3], galaxy_map_active=gate_cfg[4], galaxy_map_select_active=gate_cfg[5])
            self._last_dashboard_gate_cfg, self._last_dashboard_gate_cfg_gate = gate_cfg, gate_obj
        if not in_game:
            dash_obj = getattr(self, 'dashboard', None)
            if dash_obj is not None and getattr(dash_obj, 'is_open', False):
                dash_obj.close(silent=True)
                if callable(getattr(self, 'refresh_speech', None)):
                    self.refresh_speech()
            if dash_open:
                self.dashboard_gate.force_close()
                dash_open = False
        was_in_game = bool(getattr(self, '_was_in_game_cockpit', False))
        if (was_in_game and not in_game) or stream_ended:
            if callable(getattr(self, '_drain_in_game_sample_queues', None)):
                self._drain_in_game_sample_queues()
        self._was_in_game_cockpit = in_game
        if stream_ended and not getattr(self, '_shutdown_teardown_done', False):
            self._manual_beacon_enabled = False
            self._horizon_beacon_enabled = False
            self._seamless_beacon_auto_active = False
            self._scoop_auto_beacon_active = False
            self._interdiction_auto_beacon_active = False
            self._escape_align_active = False
            self._escape_align_is_jump = False
            self._escape_probe_active = False
            self._pending_fsd_jump_arrival = None
            self._last_beacon_mode_decision = None
            self._last_crosshair_locked = False
            if callable(getattr(self, '_reset_turn_countdown', None)):
                self._reset_turn_countdown(drain_speech=True)
            if self.spatial_beacon is not None:
                if hasattr(self.spatial_beacon, 'set_combat_state'):
                    self.spatial_beacon.set_combat_state(pursuit=False, yield_to_crosshair=False)
                if getattr(self.spatial_beacon, 'enabled', False):
                    self.spatial_beacon.set_enabled(False)
            if self.horizon_beacon is not None:
                if hasattr(self.horizon_beacon, 'update_orbital'):
                    self.horizon_beacon.update_orbital(None)
                if getattr(self.horizon_beacon, 'enabled', False):
                    self.horizon_beacon.set_enabled(False)
            if combat_audio_chk is not None:
                if getattr(combat_audio_chk, 'enabled', False):
                    combat_audio_chk.set_enabled(False)
                combat_audio_chk.update_crosshair(None)
                combat_audio_chk.update_hostiles(())
            if dock_beacon_chk is not None:
                if hasattr(dock_beacon_chk, 'update_pad'):
                    dock_beacon_chk.update_pad(None)
                if getattr(dock_beacon_chk, 'enabled', False):
                    dock_beacon_chk.set_enabled(False)
            if prox_beacon_chk is not None:
                if hasattr(prox_beacon_chk, 'update_proximity'):
                    prox_beacon_chk.update_proximity(0, impact=False, suppressed=True)
                if getattr(prox_beacon_chk, 'enabled', False):
                    prox_beacon_chk.set_enabled(False)
            collider_snd_chk = getattr(self, 'collider_soundscape', None)
            if collider_snd_chk is not None:
                if hasattr(collider_snd_chk, 'update_colliders'):
                    collider_snd_chk.update_colliders(())
                if getattr(collider_snd_chk, 'enabled', False):
                    collider_snd_chk.set_enabled(False)
            if self.compass_align is not None:
                if hasattr(self.compass_align, 'set_escape_vector_mode'):
                    self.compass_align.set_escape_vector_mode(False)
                if self.compass_align.status().get('enabled'):
                    self.compass_align.set_enabled(False)
            if self.post_jump_avoidance is not None and callable(getattr(self.post_jump_avoidance, 'reset', None)):
                self.post_jump_avoidance.reset()
            if isinstance(self.provider, UIProvider) and getattr(self.provider, '_compass_streaming', False):
                self.provider.set_compass_streaming(False, callback=None)
            td_gal = getattr(self, '_teardown_galaxy_map_state', None)
            if callable(td_gal):
                td_gal(close_snap=False)
            reset_ms = getattr(self, '_reset_mining_sonar_state', None)
            if callable(reset_ms):
                reset_ms(disable=True)
            self._shutdown_teardown_done = True
        if isinstance(self.provider, UIProvider):
            self.provider.set_gui_focus(gui_focus, paused_for_dashboard=dash_open)
        docked_now = self._read_valid_state('vehicle.docked') is True
        want_hud_monitor = (
            in_game
            and isinstance(self.provider, UIProvider)
            and effective_vehicle == 'ship'
            and not docked_now
            and gui_focus in (None, 0)
            and not dash_open
        )

        def _is_true(state_id: str) -> bool:
            return self._read_valid_state(state_id) is True

        def _tri_bool(state_id: str) -> bool | None:
            val = self._read_valid_state(state_id)
            return val if isinstance(val, bool) else None

        supercruise_tri = _tri_bool('flight.supercruise')
        fsd_jump_tri = _tri_bool('flight.fsd_jump')
        fsd_charging_tri = _tri_bool('flight.fsd_charging')
        supercruise_now = supercruise_tri is True
        fsd_jump_now = fsd_jump_tri is True
        scooping_now = _is_true('flight.scooping_fuel')
        cargo_scoop_now = _is_true('controls.cargo_scoop')
        landing_gear_now = _is_true('controls.landing_gear')
        fsd_charging_now = fsd_charging_tri is True
        hyperdrive_now = _is_true('flight.fsd_hyperdrive_charging')
        in_danger_now = _is_true('warning.danger')
        overheating_now = _is_true('warning.overheating')
        interdicted_now = _is_true('warning.interdicted')
        landed_now = _is_true('vehicle.landed')
        alt_entry = self.engine.read_state('position.altitude')
        alt_invalidated = state_entry_primary_invalidated(alt_entry)
        near_planet_alt = (
            alt_entry.status == 'current'
            and alt_entry.value is not None
        )
        near_planet_valid = (
            state_entry_is_valid(alt_entry)
            and alt_entry.value is not None
        )
        if docked_now or supercruise_now:
            self._near_body_for_escape = False

        now_m = time.monotonic()
        if near_planet_valid:
            self._last_valid_near_planet_mono = now_m
        # While OrbitalHudApp itself is live, absorb transient Status.json invalidation gaps
        # (status_changed_during_read / status_replaced_during_read / invalid_status_snapshot)
        # so PlanetaryFlightMonitor and AttitudeSpeechMonitor never reset mid-orbit.
        # Genuine LeaveBody/Docked/FSDJump/landed or valid Status with altitude=None still resets immediately.
        transient_status_gap = (
            alt_invalidated
            and self._orbital_monitor_active
            and self._orbital_hud_live
            and not docked_now
            and not landed_now
        )
        near_planet_now = near_planet_valid or transient_status_gap
        if fsd_charging_tri is True:
            if self._fsd_charge_started_mono is None:
                self._fsd_charge_started_mono = now_m
                star_adv = getattr(self, 'star_avoidance', None)
                if (
                    in_game
                    and star_adv is not None
                    and self.engine is not None
                    and not docked_now
                    and not fsd_jump_now
                    and not getattr(self, '_ship_destroyed', False)
                    and gui_focus in (None, 0)
                    and not dash_open
                    and is_fg
                ):
                    rad_snap = (
                        self.provider.latest_radar_snapshot(max_age_s=2.0)
                        if isinstance(self.provider, UIProvider)
                        else None
                    )
                    fresh_heat = self._fresh_heat_pct()
                    warn = star_adv.format_fsd_charge_thermal_warning(
                        rad_snap,
                        overheating=overheating_now,
                        heat_pct=fresh_heat,
                        scooping=scooping_now,
                    )
                    if warn:
                        self.deliver([self.engine.make_message(
                            warn, 82, f'flight:fsd_charge_hot:{time.monotonic_ns()}', scope='status',
                        )])
                        self.record('system', 'star_avoidance_alert', {
                            'trigger': 'fsd_charge_hot',
                            'text': warn,
                            'heat_pct': fresh_heat,
                            'overheating': overheating_now,
                        })
            charge_elapsed = now_m - self._fsd_charge_started_mono
            self._fsd_charge_last_true_mono = now_m
        elif fsd_charging_tri is False:
            self._fsd_charge_started_mono = None
            self._fsd_charge_last_true_mono = None
            charge_elapsed = 0.0
        else:
            charge_elapsed = (
                (now_m - self._fsd_charge_started_mono)
                if self._fsd_charge_started_mono is not None
                else 0.0
            )

        # Refresh main-thread scalar combat/target cache so UIProvider callbacks never touch unlocked StateCatalog.
        self._refresh_flight_flags_cache()
        if callable(getattr(self, '_snapshot_enhanced_context', None)):
            self._snapshot_enhanced_context(from_callback=False)
        eng_tgt = None
        if self.engine is not None:
            for sid in ('target.pilot', 'target.ship'):
                t_val = self._read_valid_state(sid)
                if isinstance(t_val, str) and t_val.strip():
                    eng_tgt = t_val.strip()
                    break
        self._cached_engine_target_name = eng_tgt

        latest_cmp = (
            self._resolve_live_compass_snapshot(self.provider.latest_compass_snapshot(max_age_s=1.5))
            if isinstance(self.provider, UIProvider)
            else None
        )
        compass_fsd_blue = bool(
            latest_cmp is not None
            and getattr(latest_cmp, 'active', False)
            and getattr(latest_cmp, 'prev_dir', 0) in (2, 4)
        )

        # Never blindly trigger escape-vector steering on a normal station departure Supercruise
        # charge just because charge_elapsed >= 4.5s; instead passively probe compass for a real
        # blue Escape Vector (prev_dir in (2, 4)) unless a real near-body/danger/planet flag holds.
        # Hold an already-active alignment across a short transient Status.json invalidation gap
        # (fsd_charging_tri is None) so a 50ms empty-file gap never tears down and restarts alignment.
        # The hold is time-bounded and never spans hyperspace transitions, ship loss, or the
        # deterministic journal transitions in _FSD_GAP_HOLD_RELEASE_EVENTS.
        last_charge_true = getattr(self, '_fsd_charge_last_true_mono', None)
        fsd_charging_gap_hold = (
            fsd_charging_tri is None
            and self._escape_align_active
            and self._fsd_charge_started_mono is not None
            and last_charge_true is not None
            and (now_m - last_charge_true) <= self.FSD_CHARGING_GAP_HOLD_S
            and not self._hyperspace_jump_in_progress
            and self._pending_fsd_jump_arrival is None
            and not getattr(self, '_ship_destroyed', False)
        )
        want_escape_align = (
            in_game
            and isinstance(self.provider, UIProvider)
            and effective_vehicle == 'ship'
            and not docked_now
            and not interdicted_now
            and (fsd_charging_now or fsd_charging_gap_hold)
            and self._pending_fsd_jump_arrival is None
            and not (getattr(self, '_hyperspace_jump_in_progress', False) and getattr(self, '_hyperspace_tunnel_observed', False))
            and not fsd_jump_now
            and gui_focus in (None, 0)
            and not dash_open
            and is_fg
            and (
                fsd_charging_gap_hold
                or compass_fsd_blue
                or hyperdrive_now
                or supercruise_now
                or (
                    not supercruise_now
                    and (
                        self._near_body_for_escape
                        or in_danger_now
                        or overheating_now
                        or near_planet_alt
                    )
                )
            )
        )
        want_escape_probe = (
            in_game
            and isinstance(self.provider, UIProvider)
            and effective_vehicle == 'ship'
            and not docked_now
            and not interdicted_now
            and fsd_charging_now
            and not fsd_jump_now
            and not supercruise_now
            and not hyperdrive_now
            and not want_escape_align
            and gui_focus in (None, 0)
            and not dash_open
            and is_fg
            and charge_elapsed >= 3.5
        )

        last_arr_mono = float(getattr(self, '_last_fsd_jump_arrival_mono', -1e9))
        jump_in_prog = bool(getattr(self, '_hyperspace_jump_in_progress', False))
        ship_dead = bool(getattr(self, '_ship_destroyed', False))
        if stream_ended or docked_now or ship_dead:
            self._hyperspace_jump_in_progress = self._hyperspace_tunnel_observed = jump_in_prog = False
            self._hyperspace_tunnel_ts_ns = self._pja_native_trigger_ts_ns = 0
        elif not jump_in_prog:
            self._hyperspace_tunnel_observed, self._hyperspace_tunnel_ts_ns = False, 0
        if not post_jump_active and self._pending_fsd_jump_arrival is None and not jump_in_prog:
            self._pja_native_trigger_ts_ns = 0
        pending_expired = (
            stream_ended or docked_now or ship_dead
            or (last_arr_mono > 0.0 and (now_m - last_arr_mono) > self._PENDING_FSD_ARRIVAL_TTL_S)
        )
        if pending_expired and self._pending_fsd_jump_arrival is not None:
            self._pending_fsd_jump_arrival = None
        native_raw, native_ts_ns = None, 0
        if self._pending_fsd_jump_arrival is not None or jump_in_prog or post_jump_active:
            fn = getattr(getattr(self, 'provider', None), 'latest_native_status_dict', None)
            if callable(fn):
                try:
                    raw_pair = fn(max_age_s=1.0)
                    if (isinstance(raw_pair, tuple) and len(raw_pair) >= 2 and isinstance(raw_pair[0], dict)
                            and type(raw_pair[1]) is int and type(raw_pair[0].get('Flags')) is int
                            and raw_pair[0]['Flags'] >= 0):
                        native_raw, native_ts_ns = raw_pair[0], raw_pair[1]
                except Exception:
                    pass
        native_flags = native_raw['Flags'] if native_raw is not None else 0
        if jump_in_prog:
            eng_zero = (not in_game and supercruise_tri is False and fsd_jump_tri is False
                        and getattr(self.engine, '_flags', None) == 0)
            native_in_tunnel = (native_raw is not None and (native_flags == 0 or bool(native_flags & (1 << 30))))
            if fsd_jump_now or eng_zero or native_in_tunnel:
                self._hyperspace_tunnel_observed = True
                if native_in_tunnel and native_ts_ns > 0:
                    self._hyperspace_tunnel_ts_ns = max(int(getattr(self, '_hyperspace_tunnel_ts_ns', 0) or 0), native_ts_ns)
        tunnel_seen = bool(getattr(self, '_hyperspace_tunnel_observed', False))
        tunnel_ts = int(getattr(self, '_hyperspace_tunnel_ts_ns', 0) or 0)
        trig_ts = int(getattr(self, '_pja_native_trigger_ts_ns', 0) or 0)
        native_sc_ready = bool(
            not in_game and not stream_ended and not frontend_blocked and not ship_dead
            and not getattr(self, '_awaiting_cockpit_location', False)
            and is_native_post_jump_supercruise_ready(
                native_raw=native_raw,
                native_ts_ns=native_ts_ns,
                is_transient_zero=(native_raw is not None and is_transient_zero_status_dict(native_raw)),
                pending_arrival=(self._pending_fsd_jump_arrival is not None),
                last_arr_mono=last_arr_mono,
                jump_in_prog=jump_in_prog,
                tunnel_seen=tunnel_seen,
                tunnel_ts=tunnel_ts,
                post_jump_active=post_jump_active,
                trig_ts=trig_ts,
            )
        )
        if self.post_jump_avoidance is not None:
            pja_in_game = in_game or native_sc_ready
            n_gui = native_raw.get('GuiFocus') if native_sc_ready else None
            pja_sc_tri = True if native_sc_ready else supercruise_tri
            pja_fj_tri = False if native_sc_ready else fsd_jump_tri
            self.post_jump_avoidance.update_context(
                docked=False if native_sc_ready else docked_now, supercruise=pja_sc_tri, fsd_jump=pja_fj_tri,
                scooping_fuel=bool(native_flags & (1 << 11)) if native_sc_ready else scooping_now,
                overheating=bool(native_flags & (1 << 20)) if native_sc_ready else overheating_now,
                interdicted=bool(native_flags & (1 << 23)) if native_sc_ready else interdicted_now,
                gui_focus=n_gui if type(n_gui) is int else gui_focus,
                dashboard_open=dash_open, foreground=(is_fg and pja_in_game), escape_vector_active=want_escape_align,
            )
            fire_arr = None
            if pja_in_game and self._pending_fsd_jump_arrival is not None:
                fire_arr, self._pending_fsd_jump_arrival = self._pending_fsd_jump_arrival, None
            elif (pja_in_game and jump_in_prog and (tunnel_seen or self._prev_fsd_jump_flag)
                  and pja_fj_tri is not True and pja_sc_tri is True):
                fire_arr = (None, None)
            if fire_arr is not None:
                self._hyperspace_jump_in_progress = self._hyperspace_tunnel_observed = False
                self._hyperspace_tunnel_ts_ns = 0
                self._pja_native_trigger_ts_ns = max(trig_ts, native_ts_ns) if native_sc_ready else 0
                if self.post_jump_avoidance.on_hyperspace_arrival(
                    star_class=fire_arr[0], ship_name=fire_arr[1] or self._current_ship_name,
                ):
                    self.record('system', 'post_jump_avoidance_started', self.post_jump_avoidance.status())
            self.state['post_jump_avoidance'] = self.post_jump_avoidance.status()
        elif in_game and self._pending_fsd_jump_arrival is not None:
            self._pending_fsd_jump_arrival = None
        self._prev_fsd_jump_flag = fsd_jump_now

        if not cargo_scoop_now:
            self._scoop_auto_suppressed = False
        want_scoop_assist = (
            in_game
            and isinstance(self.provider, UIProvider)
            and effective_vehicle == 'ship'
            and not docked_now
            and not supercruise_now
            and cargo_scoop_now
            and not (callable(getattr(self, '_is_mining_sonar_ring_suppressing_scoop', None)) and self._is_mining_sonar_ring_suppressing_scoop(in_game=in_game, vehicle_ctx=effective_vehicle, docked=docked_now, supercruise=supercruise_now))
            and gui_focus in (None, 0)
            and not dash_open
            and is_fg
            and not self._scoop_auto_suppressed
            and not beacon_err
        )

        post_jump_active = bool(self.post_jump_avoidance is not None and self.post_jump_avoidance.active)
        scoop_hud_active = bool(cargo_scoop_now and not supercruise_now and not docked_now)
        sc_mon = getattr(self, 'ship_computer_monitor', None)
        prox_hud_active = bool(
            not supercruise_now
            and not docked_now
            and sc_mon is not None
            and (sc_mon.proximity_active() or sc_mon.recent_impact())
        )
        last_mode_dec = getattr(self, '_last_beacon_mode_decision', None)
        rad_h, _rad_a, rad_tgt_ship, _rad_tgt_h = self._radar_combat_flags()
        combat_hud_active = bool(
            not supercruise_now
            and not docked_now
            and (
                rad_h
                or rad_tgt_ship
                or getattr(self, '_cached_combat_context_active', False)
                or (last_mode_dec is not None and getattr(last_mode_dec, 'is_combat', False))
            )
        )
        desired_hud_topic = (
            'all'
            if combat_hud_active
            else (
                'summary'
                if (
                    post_jump_active
                    or scoop_hud_active
                    or prox_hud_active
                    or supercruise_now
                    or near_planet_now
                    or scooping_now
                )
                else 'distance'
            )
        )
        desired_hud_interval = (
            0.45 if combat_hud_active
            else (0.5 if post_jump_active
                  else (0.6 if scoop_hud_active else (0.75 if prox_hud_active else (0.85 if (supercruise_now or near_planet_now) else 1.25))))
        )
        if isinstance(self.provider, UIProvider) and (
            want_hud_monitor != self._hud_monitor_active
            or (want_hud_monitor and (
                desired_hud_topic != self._hud_monitor_topic
                or desired_hud_interval != self._hud_monitor_interval_s
            ))
        ):
            self._hud_monitor_active = want_hud_monitor
            self._hud_monitor_topic = desired_hud_topic
            self._hud_monitor_interval_s = desired_hud_interval
            self.provider.set_hud_monitoring(
                want_hud_monitor,
                callback=(self._flight_hud_samples.put if want_hud_monitor else None),
                interval_s=desired_hud_interval,
                topic=desired_hud_topic,
            )

        want_sc_monitor = (
            in_game
            and isinstance(self.provider, UIProvider)
            and effective_vehicle == 'ship'
            and gui_focus in (None, 0, FSS_GUI_FOCUS)  # the scanner reports a failed zoom only there
            and not dash_open
        )
        desired_sc_interval = 0.4 if gui_focus == FSS_GUI_FOCUS else (1.5 if docked_now else 0.9)
        if isinstance(self.provider, UIProvider) and (
            want_sc_monitor != self._sc_monitor_active
            or (want_sc_monitor and desired_sc_interval != self._sc_monitor_interval_s)
        ):
            self._sc_monitor_active = want_sc_monitor
            self._sc_monitor_interval_s = desired_sc_interval
            if not want_sc_monitor:
                self._last_generic_hud_message = None
            self.provider.set_ship_computer_monitoring(
                want_sc_monitor,
                callback=(self._ship_computer_samples.put if want_sc_monitor else None),
                interval_s=desired_sc_interval,
            )

        if not interdicted_now:
            self._interdiction_auto_suppressed = False
        want_interdiction_beacon = (
            in_game
            and isinstance(self.provider, UIProvider)
            and effective_vehicle == 'ship'
            and not docked_now
            and interdicted_now
            and gui_focus in (None, 0)
            and not dash_open
            and is_fg
            and not self._interdiction_auto_suppressed
            and not beacon_err
        )
        if want_interdiction_beacon and not self._interdiction_auto_beacon_active:
            self._interdiction_auto_beacon_active = True
            if not self._manual_beacon_enabled:
                self._ensure_beacon_and_align()
                if self.spatial_beacon is not None and not self.spatial_beacon.enabled:
                    self.spatial_beacon.set_enabled(True)
                self.provider.set_compass_streaming(True, callback=self._on_compass_sample)
            self.record('system', 'interdiction_beacon', {'active': True})
        elif not want_interdiction_beacon and self._interdiction_auto_beacon_active:
            self._interdiction_auto_beacon_active = False
            if (
                not self._manual_beacon_enabled
                and not self._scoop_auto_beacon_active
                and not getattr(self, '_seamless_beacon_auto_active', False)
            ):
                self._last_beacon_mode_decision = None
                self._last_crosshair_locked = False
                if self.spatial_beacon is not None:
                    if hasattr(self.spatial_beacon, 'set_combat_state'):
                        self.spatial_beacon.set_combat_state(pursuit=False, yield_to_crosshair=False)
                    if self.spatial_beacon.enabled:
                        self.spatial_beacon.set_enabled(False)
                if isinstance(self.provider, UIProvider) and not want_escape_align:
                    self.provider.set_compass_streaming(False, callback=None)
                    self._latest_raw_compass_snap, self._latest_raw_compass_snap_mono = None, 0.0
            self.record('system', 'interdiction_beacon', {'active': False})

        if want_scoop_assist and not self._scoop_auto_beacon_active:
            self._scoop_auto_beacon_active = True
            if not self._manual_beacon_enabled:
                self._ensure_beacon_and_align()
                if self.spatial_beacon is not None and not self.spatial_beacon.enabled:
                    self.spatial_beacon.set_enabled(True)
                if self.compass_align is not None:
                    self.compass_align.set_enabled(True)
                self.provider.set_compass_streaming(True, callback=self._on_compass_sample)
            self.record('system', 'cargo_scoop_assist', {'active': True})
        elif not want_scoop_assist and self._scoop_auto_beacon_active:
            self._scoop_auto_beacon_active = False
            if not self._manual_beacon_enabled and not getattr(self, '_seamless_beacon_auto_active', False):
                if not self._interdiction_auto_beacon_active:
                    self._last_beacon_mode_decision = None
                    self._last_crosshair_locked = False
                    if self.spatial_beacon is not None:
                        if hasattr(self.spatial_beacon, 'set_combat_state'):
                            self.spatial_beacon.set_combat_state(pursuit=False, yield_to_crosshair=False)
                        if self.spatial_beacon.enabled:
                            self.spatial_beacon.set_enabled(False)
                if self.compass_align is not None:
                    self.compass_align.set_enabled(False)
                if isinstance(self.provider, UIProvider) and not want_escape_align and not self._interdiction_auto_beacon_active:
                    self.provider.set_compass_streaming(False, callback=None)
                    self._latest_raw_compass_snap, self._latest_raw_compass_snap_mono = None, 0.0
            self.record('system', 'cargo_scoop_assist', {'active': False})


        self._sync_dashboard_assists_and_monitors(
            _is_true=_is_true,
            cargo_scoop_now=cargo_scoop_now,
            dash_open=dash_open,
            docked_now=docked_now,
            docking_granted=docking_granted,
            docking_mon_active=docking_mon_active,
            docking_pad_live=docking_pad_live,
            frontend_blocked=frontend_blocked,
            fsd_charging_now=fsd_charging_now,
            gui_focus=gui_focus,
            horizon_err=horizon_err,
            hyperdrive_now=hyperdrive_now,
            in_game=in_game,
            interdicted_now=interdicted_now,
            is_fg=is_fg,
            landed_now=landed_now,
            landing_gear_now=landing_gear_now,
            near_planet_now=near_planet_now,
            overheating_now=overheating_now,
            post_jump_active=post_jump_active,
            prox_hud_active=prox_hud_active,
            rev=rev,
            scooping_now=scooping_now,
            supercruise_now=supercruise_now,
            ui_text_input=ui_text_input,
            vehicle_ctx=effective_vehicle,
            want_escape_align=want_escape_align,
            want_escape_probe=want_escape_probe,
        )
