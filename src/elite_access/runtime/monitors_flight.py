"""Ship-computer, flight-state, and planetary attitude monitor pollers."""
from __future__ import annotations

import math
import time

from ..flight_alert_audio import FlightAlertAudio
from ..flight_monitor import parse_normal_space_speed_ms
from ..fuel_estimate import format_fuel_runtime
from ..horizon_beacon import HorizonAudioBeacon
from ..i18n import pick
from ..planetary_monitor import is_body_self_target
from ..post_jump_avoidance import parse_heat_percent
from ..proximity_beacon import ProximityAudioBeacon
from ..scoop_target_filter import (
    REFERENCE_MAX_AGE_S,
    ScoopAlarmFilter,
    filter_collector_limpet_alarms,
    fresh_scoop_reference,
    has_proximity_only_alarm,
)
from ..ui import UIProvider
from ..ui.fss_polling import FSS_GUI_FOCUS
from .celestial_safety_sync import format_obscured_hint_if_allowed

WARNING_FROM = 75  # "Slow down" and everything more urgent


class FlightMonitorsMixin:
    """Mixin polling ShipComputerMonitor, FlightStateMonitor, and AttitudeSpeechMonitor."""

    def _without_canister_alarms(self, snap):
        """Return ship computer snapshot without proximity/impact alarms for the scooped canister."""
        self._scoop_filter_computer = getattr(self, '_scoop_filter_computer', None) or ScoopAlarmFilter()
        now = time.monotonic()
        fresh = now - float(getattr(self, '_latest_collision_snap_mono', 0.0) or 0.0) <= REFERENCE_MAX_AGE_S
        return self._scoop_filter_computer.apply(
            snap,
            getattr(self, '_latest_collision_snap', None) if fresh else None,
            fresh_scoop_reference(getattr(self, '_latest_scoop_reference', None), now),
            now,
        )

    def _without_collector_limpet_alarms(self, snap, *, scoop_open: bool):
        """Suppress pure proximity chatter from active collector limpets near the hull."""
        if not has_proximity_only_alarm(snap):
            return snap
        now = time.monotonic()
        col_snap = getattr(self, '_latest_collision_snap', None)
        col_mono = float(getattr(self, '_latest_collision_snap_mono', 0.0) or 0.0)
        if col_snap is not None and col_mono > 0.0 and (now - col_mono) > 2.5:
            col_snap = None
        get_ship = getattr(self, '_latest_ship_state_snapshot', None)
        ship_snap = get_ship() if callable(get_ship) else None
        if col_snap is None and ship_snap is not None:
            ship_col = getattr(ship_snap, 'collision', None)
            ship_mono = float(getattr(ship_snap, 'captured_mono', 0.0) or 0.0)
            if ship_col is not None and (ship_mono <= 0.0 or (now - ship_mono) <= 2.5):
                col_snap = ship_col
        get_uni = getattr(self, '_latest_universe_snapshot', None)
        uni_snap = get_uni() if callable(get_uni) else None
        return filter_collector_limpet_alarms(
            snap,
            col_snap,
            scoop_open=scoop_open,
            ship_snap=ship_snap,
            universe_snap=uni_snap,
            fallback_speed_text=getattr(self, '_latest_hud_speed_text', None),
            now_mono=now,
        )

    def _apply_ship_messages(self, snap) -> None:
        """Apply an on-demand hotkey snapshot while still speaking urgent warnings."""
        settle = getattr(self, 'alarm_settle', None)
        if settle is not None:
            snap = settle.apply(snap, time.monotonic())
        self._last_generic_hud_message = getattr(snap, 'generic_message', None)
        docked_now = self._read_valid_state('vehicle.docked') is True
        verbosity = getattr(self.controller, 'verbosity', 'normal') if self.controller is not None else 'normal'
        alerts = self.ship_computer_monitor.update(
            snap, docked=docked_now, verbosity=verbosity, suppress_safe_disengage=True,
        )
        urgent = sorted((a for a in (alerts or ()) if a[1] >= WARNING_FROM), key=lambda a: -a[1])
        if urgent:
            text = '. '.join(dict.fromkeys(a[0] for a in urgent))
            self.deliver([self.engine.make_message(text, urgent[0][1], f'{urgent[0][2]}:{time.monotonic_ns()}', scope='status')])

    def _poll_ship_computer_monitor(self, *, suppress_speech: bool = False):
        """``suppress_speech`` suppresses routine speech on hotkey reads while keeping urgent warnings."""
        if self.engine is None or self._ship_computer_samples.empty():
            return

        _val = self._read_valid_state

        docked_val = _val('vehicle.docked')
        docked_now = docked_val is True
        vehicle_now = _val('context.vehicle')
        awaiting_cockpit = bool(getattr(self, '_awaiting_cockpit_location', False))
        # Suppress transient/uninitialized flight impact & proximity alarms while docked,
        # during Main Menu -> Solo Play loading, or before post-LoadGame Location + Status settle.
        suppress_flight_alarms = bool(
            docked_now
            or awaiting_cockpit
            or vehicle_now != 'ship'
            or docked_val is not False
        )
        supercruise_now = _val('flight.supercruise') is True
        gui_focus_now = _val('navigation.gui_focus')
        dash_open_now = bool(self.dashboard_gate is not None and self.dashboard_gate.is_open)
        is_fg_now = self._is_game_foreground()
        verbosity = getattr(self.controller, 'verbosity', 'normal') if self.controller is not None else 'normal'

        docking_comp_now = bool(getattr(self, '_docking_computer_active', False))
        prox_audio_want = bool(
            getattr(self, '_proximity_audio_enabled', True)
            and not getattr(self, '_proximity_error_announced', False)
            and not suppress_flight_alarms
            and not docking_comp_now
            and not supercruise_now
            and not (_val('flight.glide_mode') is True)
            and gui_focus_now in (None, 0)
            and not dash_open_now
            and is_fg_now
        )

        scoop_open = _val('controls.cargo_scoop') is True and not supercruise_now
        batched_alerts: list[tuple[str, int, str]] = []
        prox_before = self.ship_computer_monitor.proximity_active() or self.ship_computer_monitor.recent_impact()
        latest_prox_level = 0
        latest_impact = False
        while not self.stop.is_set() and not self._ship_computer_samples.empty():
            try:
                snap = self._ship_computer_samples.get_nowait()
            except Exception:
                break
            if snap is None:
                continue
            settle = getattr(self, 'alarm_settle', None)
            if settle is not None:
                snap = settle.apply(snap, time.monotonic())
            if scoop_open:
                snap = self._without_canister_alarms(snap)
            if not supercruise_now and not suppress_flight_alarms:
                snap = self._without_collector_limpet_alarms(snap, scoop_open=scoop_open)
            self._last_generic_hud_message = getattr(snap, 'generic_message', None)
            p_state = getattr(snap, 'proximity_alarm_state', None)
            latest_prox_level = int(p_state) if isinstance(p_state, int) and p_state > 0 else 0
            latest_impact = bool(
                (getattr(snap, 'danger_visible', False) and str(getattr(snap, 'flight_alarm_text', '') or '').strip().upper() == 'IMPACT')
                or 'IMPACT' in str(getattr(snap, 'alarm_text', '') or '').upper()
                or 'IMPACT' in str(getattr(snap, 'flight_alarm_text', '') or '').upper()
            )
            prox_beacon_live = False
            if prox_audio_want and (latest_prox_level > 0 or latest_impact):
                if self.proximity_beacon is None:
                    self.proximity_beacon = ProximityAudioBeacon(enabled=True)
                if self.proximity_beacon.enabled:
                    self.proximity_beacon.update_proximity(latest_prox_level, impact=latest_impact, suppressed=False)
                    if self.proximity_beacon.status().get('backend_error'):
                        self._proximity_error_announced = True
                    else:
                        prox_beacon_live = True
            elif self.proximity_beacon is not None:
                hard_sup = bool(
                    suppress_flight_alarms
                    or gui_focus_now not in (None, 0)
                    or dash_open_now
                    or not is_fg_now
                    or not getattr(self, '_proximity_audio_enabled', True)
                )
                self.proximity_beacon.update_proximity(0, impact=False, suppressed=hard_sup)
                prox_beacon_live = bool(prox_audio_want and self.proximity_beacon.enabled and not self.proximity_beacon.status().get('backend_error'))
            obs_adv = getattr(self, 'obstacle_advisor', None)
            suppress_bare_impact = bool(obs_adv is not None and obs_adv.recently_spoke_impact())
            provider = getattr(self, 'provider', None)
            rad_for_mass = (
                provider.latest_radar_snapshot(max_age_s=2.5)
                if isinstance(provider, UIProvider)
                else None
            )
            nearby_ship_confirmed = bool(
                rad_for_mass is not None
                and getattr(rad_for_mass, 'visible', False)
                and any(
                    getattr(b, 'affiliation', None) in self._SHIP_AFFILIATIONS
                    for b in (getattr(rad_for_mass, 'blips', ()) or ())
                )
            )
            alerts = self.ship_computer_monitor.update(
                snap,
                docked=docked_now,
                verbosity=verbosity,
                suppress_safe_disengage=supercruise_now,
                proximity_audio_active=prox_beacon_live,
                suppress_impact_speech=suppress_bare_impact,
                suppress_flight_alarms=suppress_flight_alarms,
                nearby_ship_confirmed=nearby_ship_confirmed,
                scanner_open=gui_focus_now == FSS_GUI_FOCUS,
            )
            if alerts:
                if docking_comp_now:
                    alerts = [a for a in alerts if a[2] != 'sc:proximity']
                if gui_focus_now == FSS_GUI_FOCUS:
                    alerts = [a for a in alerts if not self._only_names_found_signal(a[0])
                              and not (a[2] == 'sc:right' and self._only_repeats_count(a[0]))]
                    screen = [a[0] for a in alerts if a[2] == 'sc:middle']
                    if screen and not suppress_speech:
                        self._fss_screen_said = ' '.join(screen), time.monotonic()
                batched_alerts.extend(alerts)
        prox_after = self.ship_computer_monitor.proximity_active() or self.ship_computer_monitor.recent_impact()
        if prox_after != prox_before:
            self._sync_dashboard_context()

        if suppress_speech:
            batched_alerts = [a for a in batched_alerts if a[1] >= WARNING_FROM]
        if batched_alerts:
            if not suppress_speech:
                consume_dep = getattr(self, '_consume_ship_computer_mining_depletion', None)
                if callable(consume_dep):
                    from ..mining_monitor import is_depletion_ship_computer_text

                    dep_texts = [t for t, _p, _k in batched_alerts if is_depletion_ship_computer_text(t)]
                    if dep_texts and consume_dep(dep_texts):
                        batched_alerts = [a for a in batched_alerts if not is_depletion_ship_computer_text(a[0])]
                        if not batched_alerts:
                            return
            # Merge multiple alerts from the same poll into one message sorted by priority descending
            # so a second priority>=80 alert never interrupts and silences a higher-priority alert.
            # Coalesce redundant heat/fuel_main items per individual alert BEFORE combining so
            # unrelated critical alerts (canopy breach, incoming missile, impact) are never dropped.
            ordered = sorted(batched_alerts, key=lambda item: -item[1])
            now_m = time.monotonic()
            last_at = getattr(self, '_coalesce_last_mono', None)
            if not isinstance(last_at, dict):
                last_at = {}
                self._coalesce_last_mono = last_at
            kept_ordered: list[tuple[str, int, str]] = []
            coalesced_sc: list[tuple[str, str]] = []
            batch_families_kept: set[str] = set()
            for t, p, k in ordered:
                fam = self._heat_alert_family_parts(k, t)
                if fam in ('heat', 'fuel_main', 'sca_on', 'sca_off'):
                    window = self.SCA_ALERT_COALESCE_S if fam in ('sca_on', 'sca_off') else self.HEAT_ALERT_COALESCE_S
                    prev = last_at.get(fam)
                    if (prev is not None and (now_m - prev) < window) or fam in batch_families_kept:
                        coalesced_sc.append((k, fam))
                        continue
                    batch_families_kept.add(fam)
                kept_ordered.append((t, p, k))
            for k, fam in coalesced_sc:
                if fam == 'fuel_main':
                    reason = 'fuel_alert_coalesced'
                elif fam in ('sca_on', 'sca_off'):
                    reason = 'sca_alert_coalesced'
                else:
                    reason = 'heat_alert_coalesced'
                self.record('system', 'speech_discarded', {'key': k, 'reason': reason})
            if not kept_ordered:
                return
            ordered = kept_ordered
            estimator = getattr(self, '_fuel_burn', None)
            fuel_suffix = format_fuel_runtime(estimator.minutes_remaining()) if estimator is not None else ''
            seen_txt: list[str] = []
            has_target_obscured = False
            for t, _p, k in ordered:
                if k == 'sc:target_obscured':
                    has_target_obscured = True
                if fuel_suffix and k.startswith(('sc:fuel_reserves', 'sc:fuel_drained')) and fuel_suffix not in t:
                    t = t + fuel_suffix
                if t not in seen_txt:
                    seen_txt.append(t)
            if has_target_obscured:
                provider_obs = getattr(self, 'provider', None)
                rad_snap = (
                    provider_obs.latest_radar_snapshot(max_age_s=2.0)
                    if isinstance(provider_obs, UIProvider)
                    else None
                )
                near_planet_obs = bool(
                    getattr(self, '_orbital_monitor_active', False)
                    or getattr(self, '_orbital_hud_live', False)
                    or _val('position.altitude') is not None
                )
                obscured_hint = format_obscured_hint_if_allowed(
                    self,
                    rad_snap,
                    supercruise_now=supercruise_now,
                    near_planet_obs=near_planet_obs,
                )
                if obscured_hint:
                    # Replace bare English obscured alert with actionable 3D star direction hint.
                    seen_txt = [
                        obscured_hint if 'obscured' in s.lower() else s
                        for s in seen_txt
                    ]
            if any('no hostiles in range' in s.lower() for s in seen_txt):
                provider_nh = getattr(self, 'provider', None)
                rad_nh = (
                    provider_nh.latest_radar_snapshot(max_age_s=2.5)
                    if isinstance(provider_nh, UIProvider)
                    else getattr(self, '_latest_radar_snap', None)
                )
                if rad_nh is not None and getattr(rad_nh, 'visible', False):
                    blips_nh = tuple(getattr(rad_nh, 'blips', ()) or ())
                    ship_blips_nh = tuple(
                        b for b in blips_nh if getattr(b, 'affiliation', None) in self._SHIP_AFFILIATIONS
                    )
                    hostile_nh = sum(1 for b in ship_blips_nh if getattr(b, 'affiliation', None) == 'hostile_red')
                    if ship_blips_nh and hostile_nh == 0:
                        cycle_key = self._format_bound_action_key('CycleNextTarget') or 'G'
                        no_hostile_hint = pick(
                            f'적대 표적 없음, {cycle_key} 키로 다음 함선을 선택하세요',
                            f'No hostile targets in range, press {cycle_key} to cycle next ship',
                        )
                        seen_txt = [
                            no_hostile_hint if 'no hostiles in range' in s.lower() else s
                            for s in seen_txt
                        ]
            if len(ordered) > 1:
                for fam in batch_families_kept:
                    last_at[fam] = now_m
                    opp = self._COALESCE_OPPOSITES.get(fam)
                    if opp:
                        last_at.pop(opp, None)
            combined_text = '. '.join(seen_txt)
            top_prio = ordered[0][1]
            top_key = ordered[0][2]
            msg = self.engine.make_message(combined_text, top_prio, f'{top_key}:{time.monotonic_ns()}', scope='status')
            self.deliver([msg])
            self.record('system', 'ship_computer_alert', {
                'alerts': [{'text': t, 'priority': p, 'key': k} for t, p, k in ordered],
                'combined_text': combined_text,
                'faults': list(self.ship_computer_monitor.runtime_module_faults()),
            })

    def _poll_flight_monitor(self):
        if self.engine is None or self._flight_hud_samples.empty():
            return
        latest = None
        while not self._flight_hud_samples.empty():
            try:
                latest = self._flight_hud_samples.get_nowait()
            except Exception:
                break
        if latest is None:
            return
        parsed_heat = parse_heat_percent(getattr(latest, 'heat_text', None))
        if parsed_heat is not None:
            self._latest_heat_pct = parsed_heat
            self._latest_heat_pct_mono = time.monotonic()
        if self.post_jump_avoidance is not None:
            self.post_jump_avoidance.update_hud(latest)

        _val = self._read_valid_state

        # Refresh main-thread scalar combat/target cache so UIProvider callbacks never touch unlocked StateCatalog.
        self._refresh_flight_flags_cache()
        eng_tgt = None
        if self.engine is not None:
            for sid in ('target.pilot', 'target.ship'):
                t_val = _val(sid)
                if isinstance(t_val, str) and t_val.strip():
                    eng_tgt = t_val.strip()
                    break
        self._cached_engine_target_name = eng_tgt

        latest_cmp = (
            self._resolve_live_compass_snapshot(self.provider.latest_compass_snapshot(max_age_s=1.5))
            if isinstance(self.provider, UIProvider)
            else None
        )
        fuel_main = _val('fuel.main')
        fuel_cap = _val('ship.fuel_capacity')
        fuel_ratio = (
            float(fuel_main) / float(fuel_cap)
            if isinstance(fuel_main, (int, float)) and isinstance(fuel_cap, (int, float)) and fuel_cap > 0
            else None
        )
        sc_mon = getattr(self, 'ship_computer_monitor', None)
        vehicle_now = _val('context.vehicle')
        non_ship_vehicle = vehicle_now in ('srv', 'fighter', 'on_foot')
        supercruise_now = (_val('flight.supercruise') is True) and not non_ship_vehicle
        docked_now = _val('vehicle.docked') is True
        prox_now = (not non_ship_vehicle) and (sc_mon.proximity_active() if sc_mon is not None else False)
        impact_now = (not non_ship_vehicle) and (sc_mon.recent_impact() if sc_mon is not None else False)
        ship_fb = getattr(self.controller, '_ship_feedback', None) if self.controller is not None else None
        dest_fallback = self._recent_destination_name()
        if not dest_fallback and ship_fb is not None and getattr(ship_fb, 'settlement_docking_armed', False):
            dest_fallback = getattr(ship_fb, 'last_approached_settlement', None)
        sup_fn = getattr(self, '_is_arrival_auto_target_suppressed', None)
        suppress_dest_approach = bool(callable(sup_fn) and sup_fn(from_callback=False))
        alerts = self.flight_monitor.update(
            latest,
            supercruise=supercruise_now,
            docked=docked_now,
            destination_fallback=dest_fallback,
            cargo_scoop=(_val('controls.cargo_scoop') is True),
            compass_snap=latest_cmp,
            generic_message=self._last_generic_hud_message,
            near_planet=(not non_ship_vehicle and (self._orbital_monitor_active or self._orbital_hud_live)),
            scooping_fuel=(not non_ship_vehicle and (_val('flight.scooping_fuel') is True)),
            fuel_ratio=fuel_ratio,
            supercruise_overcharge=(not non_ship_vehicle and (_val('flight.supercruise_overcharge') is True)),
            supercruise_assist=(not non_ship_vehicle and (_val('flight.supercruise_assist') is True)),
            proximity_active=prox_now,
            recent_impact=impact_now,
            suppress_destination_approach=(suppress_dest_approach or non_ship_vehicle),
            suppress_ship_flight_alerts=non_ship_vehicle,
            suppress_scoop_heat_alerts=(str(getattr(self, '_celestial_guard_mode', 'balanced') or 'balanced') != 'off'),
        )
        verbosity = getattr(self.controller, 'verbosity', 'normal') if self.controller is not None else 'normal'
        speed_ms = None
        raw_spd = getattr(latest, 'speed_text', None)
        if isinstance(raw_spd, str) and raw_spd.strip():
            cleaned_spd = raw_spd.strip()
            self._latest_hud_speed_text = cleaned_spd
            speed_ms = parse_normal_space_speed_ms(cleaned_spd.replace(',', '').strip())
        throttle_val = getattr(latest, 'throttle_desired', None)
        if throttle_val is None:
            throttle_val = getattr(latest, 'throttle_ratio', None)
        if (
            not isinstance(throttle_val, bool)
            and isinstance(throttle_val, (int, float))
            and math.isfinite(float(throttle_val))
        ):
            throttle_ratio = float(throttle_val)
        else:
            throttle_ratio = None
        align_up = (getattr(latest, 'cruise_alignment', None) or '').strip().upper()
        if supercruise_now and ('IMPACT' in align_up or impact_now):
            self._last_sc_impact_mono = time.monotonic()
            if callable(getattr(self, '_evaluate_enhanced_beacon', None)):
                self._evaluate_enhanced_beacon(enqueue_speech=True)
        last_mode_dec = getattr(self, '_last_beacon_mode_decision', None)
        combat_now = bool(
            (last_mode_dec is not None and getattr(last_mode_dec, 'is_combat', False))
            or getattr(self, '_cached_combat_context_active', False)
        )
        glide_now = _val('flight.glide_mode') is True
        docking_comp_normal = bool(getattr(self, '_docking_computer_active', False)) and not supercruise_now
        near_planet_normal = bool(
            not non_ship_vehicle
            and not supercruise_now
            and not glide_now
            and not docked_now
            and (self._orbital_monitor_active or self._orbital_hud_live)
        )
        landing_gear_down = (_val('controls.landing_gear') is True)
        body_name_f = _val('location.body')
        dest_name_f = _val('navigation.destination') or dest_fallback
        hud_tgt_f = getattr(latest, 'target_name', None) or getattr(latest, 'cruise_name', None)
        get_ship_f = getattr(self, '_latest_ship_state_snapshot', None)
        ship_snap_f = get_ship_f() if callable(get_ship_f) else None
        nav_target_f = getattr(ship_snap_f, 'nav_target', None) if ship_snap_f is not None else None
        suppress_roll_pitch_now = bool(
            near_planet_normal
            and (
                landing_gear_down
                or is_body_self_target(
                    body_name=body_name_f,
                    destination_name=dest_name_f,
                    hud_target_name=hud_tgt_f,
                    nav_target=nav_target_f,
                    approach_body_id=getattr(self, '_current_approach_body_id', None),
                    dest_body_id=getattr(self, '_current_dest_body_id', None),
                )
            )
        )
        coach_alerts = [] if (combat_now or non_ship_vehicle or docking_comp_normal) else self.flight_monitor.evaluate_maneuver_coaching(
            latest_cmp,
            speed_ms=speed_ms,
            throttle_ratio=throttle_ratio,
            prox_active=(prox_now or impact_now),
            waypoint_active=(getattr(latest_cmp, 'source', 'compass') == 'waypoint' if latest_cmp is not None else False),
            supercruise=supercruise_now,
            docked=docked_now,
            glide_mode=glide_now,
            verbosity=verbosity,
            bindings=self.bindings,
            suppress_roll_pitch=suppress_roll_pitch_now,
        )
        if coach_alerts:
            alerts = list(alerts) + list(coach_alerts)
        if alerts:
            flight_audio = getattr(self, 'flight_alert_audio', None)
            if flight_audio is not None:
                alert_keys = {k for _t, _p, k in alerts}
                cue_kind = (
                    'sc_decel_seven'
                    if 'flight:eta_seven' in alert_keys
                    else ('sc_decel_overspeed' if 'flight:eta_overspeed' in alert_keys else None)
                )
                if cue_kind is not None:
                    in_game_fn = getattr(self, '_is_in_game_cockpit', None)
                    vehicle_val = _val('context.vehicle')
                    in_game_now = (
                        (bool(in_game_fn()) and vehicle_val != 'on_foot')
                        if callable(in_game_fn)
                        else (vehicle_val in ('ship', 'srv', 'fighter'))
                    )
                    landed_now = _val('vehicle.landed') is True
                    gui_val = _val('navigation.gui_focus')
                    gui_focus_now = gui_val if type(gui_val) is int else None
                    dash_gate = getattr(self, 'dashboard_gate', None)
                    dash_open_now = bool(dash_gate is not None and dash_gate.is_open)
                    is_fg_fn = getattr(self, '_is_game_foreground', None)
                    is_fg_now = bool(is_fg_fn()) if callable(is_fg_fn) else True
                    allowed = FlightAlertAudio.context_allows(
                        in_game=in_game_now,
                        supercruise=supercruise_now,
                        docked=docked_now,
                        landed=landed_now,
                        gui_focus=gui_focus_now,
                        dashboard_open=dash_open_now,
                        foreground=is_fg_now,
                    )
                    flight_audio.play_cue(cue_kind, allowed=allowed)
            msgs = [
                self.engine.make_message(text, prio, f'{key}:{time.monotonic_ns()}', scope='status')
                for text, prio, key in alerts
            ]
            self.deliver(msgs)

    def _poll_attitude_monitor(self) -> None:
        if self.engine is None:
            return
        samples_empty = self._orbital_samples.empty()
        if samples_empty:
            if not getattr(self, '_orbital_monitor_active', False):
                return
            now_fb = time.monotonic()
            if (now_fb - getattr(self, '_last_status_planetary_poll_mono', 0.0)) < 0.25:
                return
            self._last_status_planetary_poll_mono = now_fb

        _val = self._read_valid_state

        docked_now = _val('vehicle.docked') is True
        landed_now = _val('vehicle.landed') is True
        supercruise_now = _val('flight.supercruise') is True
        glide_now = _val('flight.glide_mode') is True
        mass_locked_val = _val('flight.mass_locked')
        mass_locked_now = mass_locked_val if isinstance(mass_locked_val, bool) else None
        landing_gear_now = _val('controls.landing_gear') is True
        body_name_val = _val('location.body')
        body_name = (
            body_name_val.strip()
            if isinstance(body_name_val, str) and body_name_val.strip()
            else None
        )
        dest_val = _val('navigation.destination')
        destination_name = (
            dest_val.strip()
            if isinstance(dest_val, str) and dest_val.strip()
            else None
        )
        alt_val = _val('position.altitude')
        altitude_m = float(alt_val) if isinstance(alt_val, (int, float)) and not isinstance(alt_val, bool) else None
        alt_mean_radius = _val('position.altitude_mean_radius') is True
        pr_val = _val('position.planet_radius')
        planet_radius_m = float(pr_val) if isinstance(pr_val, (int, float)) and not isinstance(pr_val, bool) else None
        gui_focus_val = _val('navigation.gui_focus')
        gui_focus_now = gui_focus_val if type(gui_focus_val) is int else None
        dash_open_now = bool(self.dashboard_gate is not None and self.dashboard_gate.is_open)
        is_fg_now = self._is_game_foreground()
        hud_snap = (
            self.provider.latest_hud_snapshot(max_age_s=2.5)
            if isinstance(self.provider, UIProvider)
            else None
        )
        compass_snap = (
            self.provider.latest_compass_snapshot(max_age_s=1.5)
            if isinstance(self.provider, UIProvider)
            else None
        )
        verbosity = getattr(self.controller, 'verbosity', 'normal') if self.controller is not None else 'normal'
        get_ship = getattr(self, '_latest_ship_state_snapshot', None)
        ship_snap = get_ship() if callable(get_ship) else None
        ship_body_physics = getattr(ship_snap, 'body_physics', None) if ship_snap is not None else None
        ship_nav_target = getattr(ship_snap, 'nav_target', None) if ship_snap is not None else None

        latest_by_key: dict[str, tuple[str, int, str]] = {}
        planet_alerts: list[tuple[str, int, str]] = []
        fire_terrain_chime = False
        prev_hold_level = self._orbital_hold_level
        horizon_target_pitch = 0.0
        horizon_pitch_band: tuple[float, float] | None = None
        saw_cue_res = False
        processed_any_sample = False
        raw_cmp = getattr(self, '_latest_raw_compass_snap', None)
        last_mode_att = getattr(self, '_last_beacon_mode_decision', None)
        beacon_combat_tracking = bool(
            getattr(self, 'spatial_beacon', None) is not None
            and self.spatial_beacon.enabled
            and (
                (last_mode_att is not None and getattr(last_mode_att, 'is_combat', False))
                or (
                    raw_cmp is not None
                    and getattr(raw_cmp, 'active', False)
                    and getattr(raw_cmp, 'source', None) in ('radar_target', 'radar_contact')
                )
            )
        )
        while not self.stop.is_set() and not self._orbital_samples.empty():
            try:
                snap = self._orbital_samples.get_nowait()
            except Exception:
                break
            processed_any_sample = True
            alerts = self.attitude_monitor.update(
                snap, docked=docked_now, landed=landed_now, verbosity=verbosity,
            )
            if not beacon_combat_tracking:
                for text, prio, key in alerts:
                    latest_by_key[key] = (text, prio, key)
            cue_res = self.planetary_monitor.update(
                snap,
                body_name=body_name,
                destination_name=destination_name,
                altitude_m=altitude_m,
                altitude_from_mean_radius=alt_mean_radius,
                planet_radius_m=planet_radius_m,
                mass_locked=mass_locked_now,
                supercruise=supercruise_now,
                glide_mode=glide_now,
                docked=docked_now,
                landed=landed_now,
                landing_gear=landing_gear_now,
                hud_snap=hud_snap,
                compass_snap=compass_snap,
                verbosity=verbosity,
                bindings=getattr(self, 'bindings', None),
                body_physics=ship_body_physics,
                nav_target=ship_nav_target,
            )
            self._orbital_hold_level = cue_res.hold_level
            horizon_target_pitch = float(getattr(cue_res, 'target_pitch_deg', 0.0) or 0.0)
            horizon_pitch_band = getattr(cue_res, 'pitch_band', None)
            saw_cue_res = True
            if cue_res.terrain_ready_chime:
                fire_terrain_chime = True
            for text, prio, key in cue_res.alerts:
                latest_by_key[key] = (text, prio, key)
                planet_alerts.append((text, prio, key))

        if not processed_any_sample and altitude_m is not None:
            cue_res = self.planetary_monitor.update(
                None,
                body_name=body_name,
                destination_name=destination_name,
                altitude_m=altitude_m,
                altitude_from_mean_radius=alt_mean_radius,
                planet_radius_m=planet_radius_m,
                mass_locked=mass_locked_now,
                supercruise=supercruise_now,
                glide_mode=glide_now,
                docked=docked_now,
                landed=landed_now,
                landing_gear=landing_gear_now,
                hud_snap=hud_snap,
                compass_snap=compass_snap,
                verbosity=verbosity,
                bindings=getattr(self, 'bindings', None),
                body_physics=ship_body_physics,
                nav_target=ship_nav_target,
            )
            self._orbital_hold_level = cue_res.hold_level
            horizon_target_pitch = float(getattr(cue_res, 'target_pitch_deg', 0.0) or 0.0)
            horizon_pitch_band = getattr(cue_res, 'pitch_band', None)
            saw_cue_res = True
            for text, prio, key in cue_res.alerts:
                latest_by_key[key] = (text, prio, key)
                planet_alerts.append((text, prio, key))

        hb = getattr(self, 'horizon_beacon', None)
        if saw_cue_res and hb is not None:
            set_pg = getattr(hb, 'set_pitch_guidance', None)
            if callable(set_pg):
                if horizon_pitch_band is not None and len(horizon_pitch_band) == 2:
                    set_pg(
                        horizon_target_pitch,
                        band_min_deg=horizon_pitch_band[0],
                        band_max_deg=horizon_pitch_band[1],
                    )
                else:
                    set_pg(horizon_target_pitch)

        if self._orbital_hold_level != prev_hold_level and self.compass_align is not None:
            self.compass_align.update_context(orbital_hold_level=self._orbital_hold_level)

        if fire_terrain_chime and not self._horizon_error_announced:
            if self.horizon_beacon is None:
                self.horizon_beacon = HorizonAudioBeacon()
                self.horizon_beacon.update_context(
                    docked=docked_now,
                    landed=landed_now,
                    suspended=bool(
                        _val('flight.supercruise_assist') is True
                        or (bool(getattr(self, '_docking_computer_active', False)) and not supercruise_now)
                    ),
                    gui_focus=gui_focus_now,
                    dashboard_open=dash_open_now,
                    foreground=is_fg_now,
                )
            self.horizon_beacon.notify_terrain_ready()

        if 'planet:glide_window' in latest_by_key:
            tc = getattr(self, 'turn_countdown', None)
            if tc is not None and callable(getattr(tc, 'note_manual_read', None)):
                tc.note_manual_read()

        if 'planet:pull_up' in latest_by_key or 'planet:glide_window' in latest_by_key:
            latest_by_key = {
                k: v for k, v in latest_by_key.items()
                if not (k.startswith('attitude:') and v[1] < 65)
            }

        flight_audio = getattr(self, 'flight_alert_audio', None)
        if flight_audio is not None:
            cue_kind = (
                'sc_decel_seven'
                if 'planet:glide_window' in latest_by_key
                else ('sc_decel_overspeed' if 'planet:drp_overspeed' in latest_by_key else None)
            )
            if cue_kind is not None:
                in_game_fn = getattr(self, '_is_in_game_cockpit', None)
                vehicle_val = _val('context.vehicle')
                in_game_now = (
                    (bool(in_game_fn()) and vehicle_val != 'on_foot')
                    if callable(in_game_fn)
                    else (vehicle_val in ('ship', 'srv', 'fighter'))
                )
                allowed = FlightAlertAudio.context_allows(
                    in_game=in_game_now,
                    supercruise=supercruise_now,
                    docked=docked_now,
                    landed=landed_now,
                    gui_focus=gui_focus_now,
                    dashboard_open=dash_open_now,
                    foreground=is_fg_now,
                )
                flight_audio.play_cue(cue_kind, allowed=allowed)

        if planet_alerts or fire_terrain_chime:
            self.record('system', 'planetary_cue', {
                'alerts': [{'text': t, 'priority': p, 'key': k} for t, p, k in planet_alerts],
                'terrain_chime': fire_terrain_chime,
            })

        if latest_by_key:
            msgs = [
                self.engine.make_message(text, prio, f'{key}:{time.monotonic_ns()}', scope='status')
                for text, prio, key in latest_by_key.values()
            ]
            self.deliver(msgs)
