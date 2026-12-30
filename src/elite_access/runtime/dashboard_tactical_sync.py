"""Tactical monitor, boost-guard, docking, collision, and radar synchronization."""
from __future__ import annotations

import time

from ..compass_align_assist import CompassAlignAssist
from ..docking_monitor import DockingAudioBeacon
from ..horizon_beacon import HorizonAudioBeacon
from ..i18n import pick
from ..ui import UIProvider


class DashboardTacticalSyncMixin:
    """Mixin synchronizing escape-align, orbital/horizon, boost-guard, docking, collision, and radar monitors."""

    def _preserve_escape_vector_for_align(
        self,
        *,
        interdicted_now: bool,
        escape_active: bool,
        combat_mode_now: bool,
        supercruise_now: bool,
        solution,
        overheating_now: bool,
        scooping_now: bool,
    ) -> bool:
        preserve_fn = getattr(self, '_should_preserve_escape_vector', None)
        if not callable(preserve_fn):
            return bool(interdicted_now or escape_active)
        star_adv = getattr(self, 'star_avoidance', None)
        heat_fn = getattr(self, '_fresh_heat_pct', None)
        return bool(preserve_fn(
            interdicted_now=interdicted_now,
            escape_active=escape_active,
            combat_mode_now=combat_mode_now,
            supercruise_now=supercruise_now,
            solution=solution,
            overheating_now=overheating_now,
            scooping_now=scooping_now,
            heat_pct=(heat_fn() if callable(heat_fn) else None),
            obscured_now=bool(star_adv is not None and star_adv.is_obscured_armed()),
        ))

    def _sync_dashboard_assists_and_monitors(
        self,
        *,
        _is_true,
        cargo_scoop_now: bool,
        dash_open: bool,
        docked_now: bool,
        docking_granted: bool,
        docking_mon_active: bool,
        docking_pad_live: bool,
        frontend_blocked: bool = False,
        fsd_charging_now: bool,
        gui_focus,
        horizon_err: str | None,
        hyperdrive_now: bool,
        in_game: bool | None = None,
        interdicted_now: bool,
        is_fg: bool,
        landed_now: bool,
        landing_gear_now: bool,
        near_planet_now: bool,
        overheating_now: bool,
        post_jump_active: bool,
        prox_hud_active: bool,
        rev,
        scooping_now: bool,
        supercruise_now: bool,
        ui_text_input: bool,
        vehicle_ctx: str | None,
        want_escape_align: bool,
        want_escape_probe: bool,
    ) -> None:
        in_game_now = bool(vehicle_ctx in ('ship', 'srv', 'fighter', 'on_foot')) if in_game is None else bool(in_game)
        beacons_fg = bool(is_fg and in_game_now and vehicle_ctx != 'on_foot')
        if want_escape_align != self._escape_align_active:
            self._escape_align_active = want_escape_align
            if want_escape_align:
                self._escape_align_is_jump = bool(hyperdrive_now or supercruise_now)
                if self.compass_align is None:
                    align_clock = (
                        self.input_observer.gate.clock_ns
                        if self.input_observer is not None
                        else time.perf_counter_ns
                    )
                    self.compass_align = CompassAlignAssist(
                        key_sender=self._send_align_key,
                        human_input_probe=self._steering_probe,
                        on_escape_aligned=self._on_escape_aligned,
                        bindings=self.bindings,
                        clock_ns=align_clock,
                    )
                else:
                    self.compass_align.set_bindings(self.bindings)
                enh_sol_entry = getattr(self, '_latest_enhanced_solution', None)
                last_dec_entry = getattr(self, '_last_beacon_mode_decision', None)
                preserve_esc_entry = self._preserve_escape_vector_for_align(
                    interdicted_now=interdicted_now,
                    escape_active=True,
                    combat_mode_now=bool(last_dec_entry is not None and getattr(last_dec_entry, 'is_combat', False)),
                    supercruise_now=supercruise_now,
                    solution=enh_sol_entry,
                    overheating_now=overheating_now,
                    scooping_now=scooping_now,
                )
                detour_entry = bool(enh_sol_entry is not None and getattr(enh_sol_entry, 'detour_active', False)) and not preserve_esc_entry
                star_entry = bool(getattr(self, '_star_blocks_forward_path', False)) and supercruise_now and not preserve_esc_entry
                self.compass_align.update_context(
                    docked=docked_now,
                    gui_focus=gui_focus,
                    dashboard_open=dash_open,
                    foreground=beacons_fg,
                    suspended=(post_jump_active or interdicted_now or star_entry or detour_entry or _is_true('flight.supercruise_assist')),
                    orbital_active=(self._orbital_monitor_active and self._orbital_hud_live),
                    orbital_pitch_deg=self._last_orbital_pitch_deg,
                    supercruise=supercruise_now,
                    orbital_hold_level=self._orbital_hold_level,
                )
                entry_held_for_star = bool(not preserve_esc_entry and (detour_entry or star_entry))
                if entry_held_for_star:
                    self.compass_align.update_compass(None)
                self.compass_align.set_escape_vector_mode(True)
                self.provider.set_compass_streaming(True, callback=self._on_compass_sample)
                if not entry_held_for_star:
                    align_msg = (
                        pick('도약 목표 자동 정렬 중', 'Auto-aligning to jump target')
                        if self._escape_align_is_jump
                        else pick('탈출 벡터 자동 정렬 중', 'Auto-aligning to escape vector')
                    )
                    self.deliver([self.engine.make_message(
                        align_msg, 60, 'flight:escape_vector_align', scope='status',
                    )])
            else:
                self._escape_align_is_jump = False
                if self.compass_align is not None:
                    self.compass_align.set_escape_vector_mode(False)
                beacon_on = bool(self.spatial_beacon is not None and self.spatial_beacon.enabled)
                if isinstance(self.provider, UIProvider):
                    want_stream = beacon_on or self._interdiction_auto_beacon_active or want_escape_probe
                    self.provider.set_compass_streaming(
                        want_stream,
                        callback=(self._on_compass_sample if want_stream else None),
                    )
            self.record('system', 'escape_vector_align', {'active': want_escape_align})

        if want_escape_probe != self._escape_probe_active:
            self._escape_probe_active = want_escape_probe
            if isinstance(self.provider, UIProvider):
                beacon_on = bool(self.spatial_beacon is not None and self.spatial_beacon.enabled)
                want_stream = (
                    want_escape_probe
                    or self._escape_align_active
                    or beacon_on
                    or self._interdiction_auto_beacon_active
                )
                self.provider.set_compass_streaming(
                    want_stream,
                    callback=(self._on_compass_sample if want_stream else None),
                )

        docking_comp_now = bool(getattr(self, '_docking_computer_active', False))
        sca_now = _is_true('flight.supercruise_assist')
        want_orbital_monitor = (
            in_game_now
            and isinstance(self.provider, UIProvider)
            and vehicle_ctx == 'ship'
            and not docked_now
            and not landed_now
            and near_planet_now
            and gui_focus in (None, 0)
            and not dash_open
        )
        if want_orbital_monitor != self._orbital_monitor_active:
            self._orbital_monitor_active = want_orbital_monitor
            if isinstance(self.provider, UIProvider):
                self.provider.set_orbital_monitoring(
                    want_orbital_monitor,
                    callback=(self._on_orbital_sample if want_orbital_monitor else None),
                    interval_s=0.14,
                )
            if not want_orbital_monitor:
                if self.horizon_beacon is not None:
                    if callable(getattr(self.horizon_beacon, 'update_orbital', None)):
                        self.horizon_beacon.update_orbital(None)
                    if callable(getattr(self.horizon_beacon, 'set_pitch_guidance', None)):
                        self.horizon_beacon.set_pitch_guidance(0.0)
                if docked_now or landed_now or not near_planet_now:
                    self.attitude_monitor.reset()
                    self.planetary_monitor.reset()
                    self._orbital_hud_live = False
                    self._last_orbital_pitch_deg = None
                    self._orbital_hold_level = False
                    self._last_valid_near_planet_mono = 0.0
                    self._last_orbital_body_name = None
                    self._drain_queue(self._orbital_samples)
        if want_orbital_monitor and self._horizon_beacon_enabled and not horizon_err:
            if self.horizon_beacon is None:
                self.horizon_beacon = HorizonAudioBeacon()
                self._horizon_error_announced = False
            if not self.horizon_beacon.enabled:
                self.horizon_beacon.set_enabled(True)
        elif self.horizon_beacon is not None and not self._horizon_beacon_enabled and self.horizon_beacon.enabled:
            self.horizon_beacon.set_enabled(False)

        if self.horizon_beacon is not None:
            self.horizon_beacon.update_context(
                docked=docked_now,
                landed=landed_now,
                suspended=bool(sca_now or (docking_comp_now and not supercruise_now)),
                gui_focus=gui_focus,
                dashboard_open=dash_open,
                foreground=beacons_fg,
            )
            self.state['horizon_beacon'] = self.horizon_beacon.status()

        # Boost misfire safety guard: protect accidental Tab boost during docking,
        # landing gear deployed, proximity alert, or cargo scoop deployment.
        boost_vk, boost_unmod = self._resolve_boost_guard_target()
        if hasattr(self.dashboard_gate, 'configure_boost_guard'):
            guard_reason = None
            if (in_game_now and not docked_now and not supercruise_now and vehicle_ctx == 'ship'
                    and gui_focus in (None, 0) and not dash_open):
                if docking_pad_live:
                    guard_reason = 'docking_pad'
                elif docking_granted:
                    guard_reason = 'docking'
                elif landing_gear_now:
                    guard_reason = 'landing_gear'
                elif prox_hud_active:
                    guard_reason = 'proximity'
                elif cargo_scoop_now:
                    guard_reason = 'cargo_scoop'
            self.dashboard_gate.configure_boost_guard(
                enabled=boost_unmod,
                active=(guard_reason is not None),
                reason=guard_reason,
                boost_vk=boost_vk,
            )

        # Continuous-axis OS auto-repeat filter (cockpit flight axes & on-foot W/A/S/D):
        # keep menus, panels, maps, station UI, text input, and '/' dashboard 100% untouched.
        if hasattr(self.dashboard_gate, 'configure_flight_repeat_filter'):
            ui_live_for_cancel = False
            if self._is_managed_ui_provider(self.provider):
                live_fn = getattr(self.provider, 'has_live_ui_focus_for_cancel', None)
                if callable(live_fn):
                    ui_live_for_cancel = bool(live_fn())
                else:
                    ui_live_for_cancel = bool(getattr(self.provider, 'has_active_ui_context', lambda: False)())
            base_repeat_safe = bool(
                in_game_now
                and is_fg
                and gui_focus in (None, 0)
                and not dash_open
                and not ui_text_input
                and not ui_live_for_cancel
            )
            if vehicle_ctx == 'on_foot':
                from ..onfoot_steering import resolve_onfoot_repeat_vks
                flight_repeat_active = base_repeat_safe
                axis_vks = resolve_onfoot_repeat_vks(self.bindings)
            else:
                flight_repeat_active = bool(
                    base_repeat_safe
                    and vehicle_ctx in ('ship', 'fighter')
                    and not docked_now
                    and not landed_now
                )
                axis_vks = (
                    self._resolve_flight_axis_vks()
                    if hasattr(self, '_resolve_flight_axis_vks')
                    else frozenset()
                )
            hard_repeat_exit = bool(
                (not in_game_now)
                or (not is_fg)
                or gui_focus not in (None, 0)
                or dash_open
                or ui_text_input
            )
            self.dashboard_gate.configure_flight_repeat_filter(
                active=flight_repeat_active,
                axis_vks=axis_vks,
                debounce_s=(0.0 if hard_repeat_exit else 0.150),
            )

        sync_fss = getattr(self, '_sync_fss', None)
        if callable(sync_fss):
            sync_fss(gui_focus=gui_focus, in_game=in_game_now, dash_open=dash_open, foreground=beacons_fg)
        sync_onfoot = getattr(self, '_sync_onfoot_runtime', None)
        if callable(sync_onfoot):
            sync_onfoot(
                vehicle_ctx=(vehicle_ctx if in_game_now else None),
                gui_focus=gui_focus,
                dash_open=dash_open,
                is_fg=is_fg,
                ui_text_input=ui_text_input,
            )

        # Pure-RPM manual docking pad alignment monitor & audio beacon
        want_docking_monitor = (
            in_game_now
            and isinstance(self.provider, UIProvider)
            and vehicle_ctx == 'ship'
            and not docked_now
            and not supercruise_now
            and not docking_comp_now
            and gui_focus in (None, 0)
            and not dash_open
            and (docking_granted or docking_pad_live or landing_gear_now)
        )
        desired_docking_interval = 0.14 if docking_pad_live else 0.35
        cur_dock_iv = getattr(self, '_docking_monitor_interval_s', 0.35)
        if isinstance(self.provider, UIProvider) and (
            want_docking_monitor != docking_mon_active
            or (want_docking_monitor and desired_docking_interval != cur_dock_iv)
        ):
            self._docking_monitor_active = want_docking_monitor
            self._docking_monitor_interval_s = desired_docking_interval
            self.provider.set_docking_monitoring(
                want_docking_monitor,
                callback=(self._on_docking_sample if want_docking_monitor else None),
                interval_s=desired_docking_interval,
            )
            dock_beacon = getattr(self, 'docking_beacon', None)
            if not want_docking_monitor:
                if dock_beacon is not None and callable(getattr(dock_beacon, 'update_pad', None)):
                    dock_beacon.update_pad(None)
                if docked_now or supercruise_now or docking_comp_now:
                    self._docking_pad_live = False
                    dock_mon = getattr(self, 'docking_monitor', None)
                    if dock_mon is not None:
                        dock_mon.reset()
                    dock_q = getattr(self, '_docking_samples', None)
                    if dock_q is not None:
                        self._drain_queue(dock_q)
        dock_beacon = getattr(self, 'docking_beacon', None)
        dock_err_ann = bool(getattr(self, '_docking_error_announced', False))
        if want_docking_monitor and docking_granted and docking_pad_live and not dock_err_ann:
            if dock_beacon is None:
                dock_beacon = DockingAudioBeacon()
                self.docking_beacon = dock_beacon
            if not dock_beacon.enabled:
                dock_beacon.set_enabled(True)
        elif dock_beacon is not None and (not want_docking_monitor or not docking_granted or not docking_pad_live) and dock_beacon.enabled:
            dock_beacon.set_enabled(False)
        if dock_beacon is not None:
            dock_beacon.update_context(
                docked=docked_now,
                gui_focus=gui_focus,
                dashboard_open=dash_open,
                foreground=beacons_fg,
            )
            dock_status = dock_beacon.status()
            self.state['docking_beacon'] = dock_status
            dock_err = dock_status.get('backend_error') if isinstance(dock_status, dict) else None
            if dock_err and not bool(getattr(self, '_docking_error_announced', False)):
                self._docking_error_announced = True
                err_text = pick(
                    '도킹 유도음 오디오를 시작할 수 없습니다.',
                    'Could not start docking audio beacon.',
                )
                self.deliver([self.engine.make_message(
                    err_text, 55, f'hud:docking_beacon_error:{time.monotonic_ns()}', scope='dashboard',
                )])
                self.record('system', 'docking_beacon_error', {
                    'backend_error': dock_err,
                    'text': err_text,
                })
        prox_beacon_err = getattr(self, 'proximity_beacon', None)
        if prox_beacon_err is not None:
            prox_status = prox_beacon_err.status()
            prox_err = prox_status.get('backend_error') if isinstance(prox_status, dict) else None
            prox_already_spoken = (
                bool(getattr(self, '_proximity_error_announced', False))
                and getattr(self, '_proximity_error_spoken_beacon', None) is prox_beacon_err
            )
            if prox_err and not prox_already_spoken:
                self._proximity_error_announced = True
                self._proximity_error_spoken_beacon = prox_beacon_err
                err_text = pick(
                    '근접 경고 오디오를 시작할 수 없습니다.',
                    'Could not start proximity warning audio.',
                )
                self.deliver([self.engine.make_message(
                    err_text, 55, f'hud:proximity_beacon_error:{time.monotonic_ns()}', scope='dashboard',
                )])
                self.record('system', 'proximity_beacon_error', {
                    'backend_error': prox_err,
                    'text': err_text,
                })

        # Combat & survival Scaleform HUD monitor (HUDRing, TargetSights, Interdiction, FuelScoop, Notifications, HyperspaceInfo)
        hardpoints_now = _is_true('controls.hardpoints')

        # Pure-RPM 3D Mining Asteroid Sonar (evaluated BEFORE cs/radar intervals so combat
        # preemption immediately updates _last_beacon_mode_decision and cadence in one pass).
        sync_ms = getattr(self, '_sync_mining_sonar_context', None)
        mining_sonar_fast_pose = bool(sync_ms(
            in_game_now=in_game_now,
            vehicle_ctx=vehicle_ctx,
            docked_now=docked_now,
            landed_now=landed_now,
            supercruise_now=supercruise_now,
            fsd_jump_now=_is_true('flight.fsd_jump'),
            glide_now=_is_true('flight.glide_mode'),
            interdicted_now=interdicted_now,
            docking_comp_now=bool(getattr(self, '_docking_computer_active', False)),
            cargo_scoop_now=cargo_scoop_now,
            hardpoints_now=hardpoints_now,
            analysis_mode_now=_is_true('controls.hud_analysis_mode'),
            in_danger_now=_is_true('warning.danger'),
            gui_focus=gui_focus,
            dash_open=dash_open,
            beacons_fg=beacons_fg,
        )) if callable(sync_ms) else False

        want_cs_monitor = (
            in_game_now
            and isinstance(self.provider, UIProvider)
            and vehicle_ctx in ('ship', 'srv')
            and not docked_now
            and gui_focus in (None, 0)
            and not dash_open
        )
        desired_cs_read_combat = (vehicle_ctx == 'ship' and not supercruise_now)
        desired_cs_interval = (
            0.45
            if (interdicted_now or scooping_now or fsd_charging_now or (hardpoints_now and not mining_sonar_fast_pose))
            else (1.8 if mining_sonar_fast_pose else 1.1)
        )
        cs_mon_active = bool(getattr(self, '_cs_monitor_active', False))
        cur_cs_iv = getattr(self, '_cs_monitor_interval_s', 1.1)
        cur_cs_cmb = bool(getattr(self, '_cs_monitor_read_combat', True))
        if isinstance(self.provider, UIProvider) and (
            want_cs_monitor != cs_mon_active
            or (want_cs_monitor and (
                desired_cs_interval != cur_cs_iv
                or desired_cs_read_combat != cur_cs_cmb
            ))
        ):
            self._cs_monitor_active = want_cs_monitor
            self._cs_monitor_interval_s = desired_cs_interval
            self._cs_monitor_read_combat = desired_cs_read_combat
            self.provider.set_combat_survival_monitoring(
                want_cs_monitor,
                callback=(self._on_combat_survival_sample if want_cs_monitor else None),
                interval_s=desired_cs_interval,
                read_combat=desired_cs_read_combat,
            )
            if not want_cs_monitor and docked_now:
                cs_mon = getattr(self, 'combat_survival_monitor', None)
                if cs_mon is not None:
                    cs_mon.reset()
                cs_q = getattr(self, '_combat_survival_samples', None)
                if cs_q is not None:
                    self._drain_queue(cs_q)

        # Pure-RPM CollisionWarning obstacle avoidance + 3D flight trajectory monitor
        ship_dead = bool(getattr(self, '_ship_destroyed', False))
        want_collision_monitor = (
            in_game_now
            and isinstance(self.provider, UIProvider)
            and vehicle_ctx == 'ship'
            and not docked_now
            and not ship_dead
            and not supercruise_now
            and gui_focus in (None, 0)
            and not dash_open
        )
        desired_col_interval = 0.05 if mining_sonar_fast_pose else 0.28
        col_mon_active = bool(getattr(self, '_collision_monitor_active', False))
        cur_col_iv = getattr(self, '_collision_monitor_interval_s', 0.28)
        if isinstance(self.provider, UIProvider) and (
            want_collision_monitor != col_mon_active
            or (want_collision_monitor and desired_col_interval != cur_col_iv)
        ):
            self._collision_monitor_active = want_collision_monitor
            self._collision_monitor_interval_s = desired_col_interval
            self.provider.set_collision_monitoring(
                want_collision_monitor,
                callback=(self._on_collision_sample if want_collision_monitor else None),
                interval_s=desired_col_interval,
            )
            if not want_collision_monitor:
                prox_b = getattr(self, 'proximity_beacon', None)
                if prox_b is not None:
                    prox_b.update_obstacle_evasion(impact_state=0, suppressed=False)
                if docked_now or supercruise_now:
                    obs_adv = getattr(self, 'obstacle_advisor', None)
                    if obs_adv is not None:
                        obs_adv.reset()
                    col_q = getattr(self, '_collision_samples', None)
                    if col_q is not None:
                        self._drain_queue(col_q)

        # Pure-RPM RadarRenderSystem 3D radar monitor (stars/bodies + ships in both SC & normal space)
        want_radar_monitor = (
            in_game_now
            and isinstance(self.provider, UIProvider)
            and vehicle_ctx == 'ship'
            and not docked_now
            and not ship_dead
            and gui_focus in (None, 0)
            and not dash_open
        )
        star_adv_ctx = getattr(self, 'star_avoidance', None)
        star_hot_or_obscured = bool(
            overheating_now
            or scooping_now
            or post_jump_active
            or (star_adv_ctx is not None and star_adv_ctx.is_obscured_armed())
        )
        last_mode_dec = getattr(self, '_last_beacon_mode_decision', None)
        mining_peaceful = bool(
            mining_sonar_fast_pose
            and not (last_mode_dec is not None and getattr(last_mode_dec, 'is_combat', False))
        )
        in_combat_tracking = bool(
            not supercruise_now
            and not mining_peaceful
            and (
                hardpoints_now
                or (last_mode_dec is not None and getattr(last_mode_dec, 'is_combat', False))
            )
        )
        want_fast_radar_target = bool(
            self._scoop_auto_beacon_active
            or self._manual_beacon_enabled
            or getattr(self, '_seamless_beacon_auto_active', False)
            or (self.spatial_beacon is not None and self.spatial_beacon.enabled)
        )
        beacon_tracking_active = bool(
            self._manual_beacon_enabled
            or getattr(self, '_seamless_beacon_auto_active', False)
        )
        if beacon_tracking_active and in_combat_tracking:
            desired_radar_interval = 0.05
        elif mining_peaceful:
            desired_radar_interval = 0.35
        elif want_fast_radar_target:
            desired_radar_interval = 0.12
        elif star_hot_or_obscured or hardpoints_now:
            desired_radar_interval = 0.22
        else:
            desired_radar_interval = 0.40
        rad_mon_active = bool(getattr(self, '_radar_monitor_active', False))
        cur_rad_iv = getattr(self, '_radar_monitor_interval_s', 0.35)
        if isinstance(self.provider, UIProvider) and (
            want_radar_monitor != rad_mon_active
            or (want_radar_monitor and desired_radar_interval != cur_rad_iv)
        ):
            self._radar_monitor_active = want_radar_monitor
            self._radar_monitor_interval_s = desired_radar_interval
            self.provider.set_radar_monitoring(
                want_radar_monitor,
                callback=(self._on_radar_sample if want_radar_monitor else None),
                interval_s=desired_radar_interval,
            )
            if not want_radar_monitor:
                prox_b = getattr(self, 'proximity_beacon', None)
                if prox_b is not None:
                    prox_b.update_star_evasion(active=False, suppressed=False)
                if docked_now:
                    if star_adv_ctx is not None:
                        star_adv_ctx.reset()
                    rad_q = getattr(self, '_radar_samples', None)
                    if rad_q is not None:
                        self._drain_queue(rad_q)

        sync_gal = getattr(self, '_sync_galaxy_map_monitor', None)
        if callable(sync_gal):
            sync_gal(in_game_now=in_game_now, is_fg=is_fg, dash_open=dash_open, gui_focus=gui_focus)

        prox_beacon = getattr(self, 'proximity_beacon', None)
        if prox_beacon is not None:
            hard_suppressed = bool(
                (not in_game_now)
                or vehicle_ctx != 'ship'
                or docked_now
                or gui_focus not in (None, 0)
                or dash_open
                or not is_fg
                or not getattr(self, '_proximity_audio_enabled', True)
            )
            if hard_suppressed:
                prox_beacon.update_proximity(0, impact=False, suppressed=True)
            elif supercruise_now:
                # Clear normal-space proximity & obstacle evasion without suppressing supercruise star evasion.
                prox_beacon.update_proximity(0, impact=False, suppressed=False)
            self.state['proximity_beacon'] = prox_beacon.status()

        collider_snd = getattr(self, 'collider_soundscape', None)
        if collider_snd is not None:
            fsd_jump_snd = bool(
                _is_true('flight.fsd_jump')
                or getattr(self, '_hyperspace_jump_in_progress', False)
            )
            collider_snd.update_context(
                docked=docked_now,
                gui_focus=gui_focus,
                dashboard_open=dash_open,
                foreground=(beacons_fg and not fsd_jump_snd),
            )
            if fsd_jump_snd and hasattr(collider_snd, 'update_colliders'):
                collider_snd.update_colliders(())
            self.state['collider_soundscape'] = collider_snd.status()
        enh_sol_cur = getattr(self, '_latest_enhanced_solution', None)
        if enh_sol_cur is not None:
            self.state['enhanced_beacon'] = enh_sol_cur.to_record()

        if (
            self.spatial_beacon is not None
            or self.compass_align is not None
            or getattr(self, 'combat_audio', None) is not None
        ):
            if self.spatial_beacon is not None:
                self.spatial_beacon.update_context(
                    docked=docked_now,
                    gui_focus=gui_focus,
                    dashboard_open=dash_open,
                    foreground=beacons_fg,
                )
                self.state['spatial_beacon'] = self.spatial_beacon.status()
            if getattr(self, 'combat_audio', None) is not None:
                self.combat_audio.update_context(
                    docked=docked_now,
                    gui_focus=gui_focus,
                    dashboard_open=dash_open,
                    foreground=beacons_fg,
                )
                self.state['combat_audio'] = self.combat_audio.status()
            if self.compass_align is not None:
                combat_now_align = bool(last_mode_dec is not None and getattr(last_mode_dec, 'is_combat', False))
                preserve_esc_align = self._preserve_escape_vector_for_align(
                    interdicted_now=interdicted_now,
                    escape_active=bool(self._escape_align_active),
                    combat_mode_now=combat_now_align,
                    supercruise_now=supercruise_now,
                    solution=enh_sol_cur,
                    overheating_now=overheating_now,
                    scooping_now=scooping_now,
                )
                detour_active_now = bool(enh_sol_cur is not None and getattr(enh_sol_cur, 'detour_active', False)) and not preserve_esc_align
                star_blocks = bool(getattr(self, '_star_blocks_forward_path', False)) and supercruise_now and not preserve_esc_align
                combat_blocks_align = combat_now_align and not self._escape_align_active
                sca_blocks_align = _is_true('flight.supercruise_assist')
                self.compass_align.update_context(
                    docked=docked_now,
                    gui_focus=gui_focus,
                    dashboard_open=dash_open,
                    foreground=beacons_fg,
                    suspended=(post_jump_active or interdicted_now or star_blocks or detour_active_now or combat_blocks_align or sca_blocks_align),
                    orbital_active=(self._orbital_monitor_active and self._orbital_hud_live),
                    orbital_pitch_deg=self._last_orbital_pitch_deg,
                    supercruise=supercruise_now,
                    orbital_hold_level=self._orbital_hold_level,
                )
                if self._escape_align_active and not preserve_esc_align and (detour_active_now or star_blocks):
                    self.compass_align.update_compass(None)
                self.state['compass_align'] = self.compass_align.status()
        if rev is not None:
            compass_streaming_after = bool(
                self._escape_align_active
                or self._escape_probe_active
                or self._scoop_auto_beacon_active
                or self._interdiction_auto_beacon_active
                or getattr(self, '_seamless_beacon_auto_active', False)
                or (self.spatial_beacon is not None and self.spatial_beacon.enabled)
                or (self.compass_align is not None and self.compass_align.status().get('enabled'))
                or getattr(self.provider, '_compass_streaming', False)
            )
            self._last_dashboard_sync_key = self._build_dashboard_sync_key(
                rev=rev,
                dash_open=dash_open,
                is_fg=is_fg,
                compass_streaming=compass_streaming_after,
                post_jump_active=post_jump_active,
                ui_text_input=ui_text_input,
                bindings_fp=self._bindings_fingerprint(),
                in_game=in_game_now,
                frontend_blocked=frontend_blocked,
            )
