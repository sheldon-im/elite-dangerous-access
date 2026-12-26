"""Collision, 3D radar, manual docking, and combat/survival monitor pollers."""
from __future__ import annotations

from collections.abc import Mapping
import math
import time

from ..accessibility import AccessibilityEngine
from ..combat_arbiter import detect_defense_modules, evaluate_combat_range, resolve_firing_cone_deg
from ..combat_tactical_monitor import _parse_pct
from ..proximity_beacon import ProximityAudioBeacon
from ..scoop_target_filter import (
    COLLECTED_GRACE_S,
    PROXIMITY_ONLY_MAX_M,
    ScoopTargetFilter,
    fresh_scoop_reference,
    is_scoop_reading,
    scoop_target_distance_m,
)
from ..state_catalog import state_entry_value
from ..ui import UIProvider

_ORIG_COMPANION_SNAPSHOT = AccessibilityEngine.companion_snapshot
_ORIG_LOADOUT_MODULES = AccessibilityEngine.loadout_modules


class TacticalMonitorsMixin:
    """Mixin polling collision, radar, manual docking, and combat/survival monitors."""

    def _poll_collision_monitor(self, *, suppress_speech: bool = False) -> None:
        col_q = getattr(self, '_collision_samples', None)
        if self.engine is None:
            return
        _val = self._read_valid_state
        scoop_state = _val('controls.cargo_scoop')
        forget_canister = getattr(self, '_forget_scoop_canister', None)
        if scoop_state is False and callable(forget_canister):
            # Closed for certain, not just unreadable for a moment.
            forget_canister()
        if col_q is None or col_q.empty():
            return

        docked_now = _val('vehicle.docked') is True
        supercruise_now = _val('flight.supercruise') is True
        gui_focus_now = _val('navigation.gui_focus')
        dash_open_now = bool(self.dashboard_gate is not None and self.dashboard_gate.is_open)
        is_fg_now = self._is_game_foreground()
        docking_comp_now = bool(getattr(self, '_docking_computer_active', False))
        allow_speech = (
            not suppress_speech
            and not docked_now
            and not docking_comp_now
            and not supercruise_now
            and gui_focus_now in (None, 0)
            and not dash_open_now
            and is_fg_now
        )
        prox_audio_want = bool(
            getattr(self, '_proximity_audio_enabled', True)
            and not getattr(self, '_proximity_error_announced', False)
            and not docked_now
            and not docking_comp_now
            and not supercruise_now
            and gui_focus_now in (None, 0)
            and not dash_open_now
            and is_fg_now
        )

        obs_adv = getattr(self, 'obstacle_advisor', None)
        traj_rec = getattr(self, 'trajectory_recorder', None)
        scoop_open = scoop_state is True and not supercruise_now
        latest_snap = None
        samples: list = []
        while not self.stop.is_set() and not col_q.empty():
            try:
                snap = col_q.get_nowait()
            except Exception:
                break
            if snap is None:
                continue
            if traj_rec is not None:
                trec = traj_rec.update(snap)
                if trec is not None:
                    self.record('native', 'flight_trajectory', trec)
            if scoop_open:
                self._scoop_filter_alerts = getattr(self, '_scoop_filter_alerts', None) or ScoopTargetFilter()
                now_scoop = time.monotonic()
                snap = self._scoop_filter_alerts.apply(snap, fresh_scoop_reference(
                    getattr(self, '_latest_scoop_reference', None), now_scoop), now_scoop)
            latest_snap = snap
            samples.append(snap)

        evasion_audio_live = False
        if latest_snap is not None:
            feed_ms = getattr(self, '_feed_mining_sonar_pose', None)
            if callable(feed_ms):
                feed_ms(latest_snap)
            sol = (
                self._evaluate_enhanced_beacon(enqueue_speech=(not suppress_speech))
                if callable(getattr(self, '_evaluate_enhanced_beacon', None))
                else None
            )
            collider_snd = getattr(self, 'collider_soundscape', None)
            soundscape_ok = bool(
                prox_audio_want
                and collider_snd is not None
                and collider_snd.enabled
                and not collider_snd.status().get('backend_error')
                and sol is not None
                and bool(sol.colliders)
            )
            prev_imp = getattr(self, '_prev_collision_impact_state', 0)
            self._prev_collision_impact_state = int(latest_snap.impact_state or 0)
            close_hit = bool(
                latest_snap.impact_state == 2
                and (
                    prev_imp < 2
                    or (latest_snap.impact_distance_m is not None and float(latest_snap.impact_distance_m) <= 15.0)
                )
            )
            if close_hit and prox_audio_want and callable(getattr(self, '_play_collider_impact', None)):
                self._play_collider_impact(intensity=0.95)
            has_evasion_cue = (
                latest_snap.impact_state in (1, 2)
                and (latest_snap.escape_local_ruf is not None or latest_snap.escape_direction_code is not None)
            )
            if soundscape_ok:
                evasion_audio_live = True
                if self.proximity_beacon is not None:
                    self.proximity_beacon.update_obstacle_evasion(impact_state=0, suppressed=False)
            elif prox_audio_want and has_evasion_cue:
                if self.proximity_beacon is None:
                    self.proximity_beacon = ProximityAudioBeacon(enabled=True)
                if self.proximity_beacon.enabled:
                    evasion_audio_live = self.proximity_beacon.update_obstacle_evasion(
                        impact_state=latest_snap.impact_state,
                        escape_local_ruf=latest_snap.escape_local_ruf,
                        escape_direction_code=latest_snap.escape_direction_code,
                        distance_m=latest_snap.impact_distance_m,
                        suppressed=False,
                    )
                    if self.proximity_beacon.status().get('backend_error'):
                        self._proximity_error_announced = True
                        evasion_audio_live = False
            elif self.proximity_beacon is not None:
                hard_sup_col = bool(
                    docked_now
                    or gui_focus_now not in (None, 0)
                    or dash_open_now
                    or not is_fg_now
                    or not getattr(self, '_proximity_audio_enabled', True)
                )
                self.proximity_beacon.update_obstacle_evasion(
                    impact_state=0,
                    suppressed=hard_sup_col,
                )
            if self.proximity_beacon is not None:
                self.state['proximity_beacon'] = self.proximity_beacon.status()

        best_alert: tuple[str, int, str] | None = None
        if obs_adv is not None:
            for snap in samples:
                alert = obs_adv.update(
                    snap,
                    docked=docked_now,
                    supercruise=supercruise_now,
                    audio_evasion_active=evasion_audio_live,
                )
                if alert is not None and (best_alert is None or alert[1] >= best_alert[1]):
                    best_alert = alert

        if latest_snap is not None:
            summary: dict = {
                'active': True,
                'impact_state': latest_snap.impact_state,
                'proximity_state': latest_snap.proximity_state,
                'impact_distance_m': round(latest_snap.impact_distance_m, 1) if latest_snap.impact_distance_m is not None else None,
                'escape_direction': latest_snap.escape_direction_code,
            }
            if traj_rec is not None:
                summary.update(traj_rec.status())
            self.state['collision_spatial'] = summary

        if best_alert is not None and allow_speech:
            text, prio, key = best_alert
            msg = self.engine.make_message(text, prio, f'{key}:{time.monotonic_ns()}', scope='status')
            self.deliver([msg])
            self.record('system', 'obstacle_avoidance_alert', {
                'text': text,
                'priority': prio,
                'key': key,
                'snapshot': None if latest_snap is None else latest_snap.to_record(),
            })

    def _poll_radar_monitor(self, *, suppress_speech: bool = False) -> None:
        rad_q = getattr(self, '_radar_samples', None)
        if self.engine is None or rad_q is None or rad_q.empty():
            return

        latest_snap = None
        while not self.stop.is_set() and not rad_q.empty():
            try:
                snap = rad_q.get_nowait()
            except Exception:
                break
            if snap is not None:
                latest_snap = snap
        if latest_snap is None:
            return

        _val = self._read_valid_state

        docked_now = _val('vehicle.docked') is True
        supercruise_now = _val('flight.supercruise') is True
        glide_now = _val('flight.glide_mode') is True
        overheating_now = _val('warning.overheating') is True
        scooping_now = _val('flight.scooping_fuel') is True
        body_name_now = _val('location.body')
        dest_name_now = _val('navigation.destination')
        near_planet_now = bool(
            getattr(self, '_orbital_monitor_active', False)
            or getattr(self, '_orbital_hud_live', False)
            or _val('position.altitude') is not None
        )
        approach_bid = getattr(self, '_current_approach_body_id', None)
        dest_bid = getattr(self, '_status_dest_body_id', None)
        same_body_dest = bool(
            (approach_bid is not None and dest_bid is not None and approach_bid == dest_bid)
            or (
                isinstance(body_name_now, str)
                and isinstance(dest_name_now, str)
                and body_name_now.strip()
                and dest_name_now.strip().casefold() == body_name_now.strip().casefold()
            )
        )
        landing_approach_now = bool(near_planet_now and (glide_now or same_body_dest))
        gui_focus_now = _val('navigation.gui_focus')
        dash_open_now = bool(self.dashboard_gate is not None and self.dashboard_gate.is_open)
        is_fg_now = self._is_game_foreground()

        post_jump_active = bool(self.post_jump_avoidance is not None and self.post_jump_avoidance.active)
        impact_now = bool(self.ship_computer_monitor.recent_impact())
        allow_audio = bool(
            getattr(self, '_proximity_audio_enabled', True)
            and not getattr(self, '_proximity_error_announced', False)
            and not docked_now
            and not post_jump_active
            and gui_focus_now in (None, 0)
            and not dash_open_now
            and is_fg_now
        )
        allow_speech = (
            not suppress_speech
            and not docked_now
            and not post_jump_active
            and gui_focus_now in (None, 0)
            and not dash_open_now
            and is_fg_now
        )

        self.state['radar_3d'] = latest_snap.to_record()
        enh_sol = (
            self._evaluate_enhanced_beacon(enqueue_speech=(not suppress_speech))
            if callable(getattr(self, '_evaluate_enhanced_beacon', None))
            else None
        )
        collider_snd = getattr(self, 'collider_soundscape', None)
        beacon_guiding_star = bool(self.spatial_beacon is not None and self.spatial_beacon.enabled)
        soundscape_star_active = bool(
            allow_audio
            and beacon_guiding_star
            and collider_snd is not None
            and collider_snd.enabled
            and not collider_snd.status().get('backend_error')
            and enh_sol is not None
            and enh_sol.detour_active
            and bool(enh_sol.colliders)
        )
        star_adv = getattr(self, 'star_avoidance', None)
        if star_adv is None:
            return

        # Pre-check audio availability before evaluating speech cooldowns.
        # When Enhanced 3D Beacon detour + 3D collider soundscape is actively guiding,
        # suppress redundant legacy verbal star-evasion chatter.
        suppress_legacy_star_speech = (not allow_speech) or bool(
            soundscape_star_active
            and enh_sol is not None
            and enh_sol.detour_active
            and self.spatial_beacon is not None
            and self.spatial_beacon.enabled
        )
        decision = star_adv.evaluate(
            latest_snap,
            overheating=overheating_now,
            heat_pct=self._fresh_heat_pct(),
            scooping=scooping_now,
            impact=impact_now,
            supercruise=supercruise_now,
            body_is_planet=near_planet_now,
            suppress_planet_looming=landing_approach_now,
            audio_evasion_active=(allow_audio or soundscape_star_active),
            suppress_speech=suppress_legacy_star_speech,
        )
        prev_blocks = bool(getattr(self, '_star_blocks_forward_path', False))
        new_blocks = bool(decision.blocks_forward_path and supercruise_now and not docked_now)
        if new_blocks != prev_blocks:
            self._star_blocks_forward_path = new_blocks
            self._sync_dashboard_context()

        if soundscape_star_active:
            if self.proximity_beacon is not None:
                self.proximity_beacon.update_star_evasion(
                    active=False,
                    behind_safe=decision.behind_safe,
                    suppressed=False,
                )
        elif allow_audio and decision.audio_active:
            if self.proximity_beacon is None:
                self.proximity_beacon = ProximityAudioBeacon(enabled=True)
            if self.proximity_beacon.enabled:
                self.proximity_beacon.update_star_evasion(
                    active=True,
                    escape_local_ruf=decision.escape_local_ruf,
                    escape_direction_code=decision.escape_direction_code,
                    urgency=decision.urgency,
                    behind_safe=decision.behind_safe,
                    suppressed=False,
                )
                if self.proximity_beacon.status().get('backend_error'):
                    self._proximity_error_announced = True
        elif self.proximity_beacon is not None:
            self.proximity_beacon.update_star_evasion(
                active=False,
                behind_safe=decision.behind_safe,
                suppressed=False,
            )
        if self.proximity_beacon is not None:
            self.state['proximity_beacon'] = self.proximity_beacon.status()

        if decision.speech and allow_speech:
            msg = self.engine.make_message(
                decision.speech,
                decision.priority,
                f'{decision.key or "star:evade"}:{time.monotonic_ns()}',
                scope='status',
            )
            self.deliver([msg])
            self.record('system', 'star_avoidance_alert', {
                'trigger': 'thermal_radar',
                'text': decision.speech,
                'priority': decision.priority,
                'behind_safe': decision.behind_safe,
                'escape_direction': decision.escape_direction_code,
                'radar': latest_snap.to_record(),
            })

    def _poll_docking_monitor(self) -> None:
        if self.engine is None or self._docking_samples.empty():
            return

        _val = self._read_valid_state

        docked_now = _val('vehicle.docked') is True
        landing_gear_now = _val('controls.landing_gear') is True
        hud_snap = (
            self.provider.latest_hud_snapshot(max_age_s=2.5)
            if isinstance(self.provider, UIProvider)
            else None
        )
        verbosity = getattr(self.controller, 'verbosity', 'normal') if self.controller is not None else 'normal'

        all_alerts: list[tuple[str, int, str]] = []
        pad_active_changed = False
        prev_pad_live = self._docking_pad_live
        while not self.stop.is_set() and not self._docking_samples.empty():
            try:
                snap = self._docking_samples.get_nowait()
            except Exception:
                break
            res = self.docking_monitor.update(
                snap,
                docking_info_text=(getattr(hud_snap, 'docking_info_text', None) if hud_snap is not None else None),
                docking_speed_too_fast=(getattr(hud_snap, 'docking_speed_too_fast', None) if hud_snap is not None else None),
                landing_gear=landing_gear_now,
                docked=docked_now,
                pad_number=self._docking_pad_number,
                verbosity=verbosity,
                docking_granted=bool(getattr(self, '_docking_granted_active', False)),
            )
            self._docking_pad_live = bool(res.pad_active)
            if res.alerts:
                all_alerts.extend(res.alerts)
        if self._docking_pad_live != prev_pad_live:
            pad_active_changed = True
        if pad_active_changed:
            self._sync_dashboard_context()
        if all_alerts:
            msgs = [
                self.engine.make_message(text, prio, f'{key}:{time.monotonic_ns()}', scope='status')
                for text, prio, key in all_alerts
            ]
            self.deliver(msgs)
            self.record('system', 'docking_pad_alert', {
                'alerts': [{'text': t0, 'priority': p0, 'key': k0} for t0, p0, k0 in all_alerts],
                'pad_number': self._docking_pad_number,
                'pad_active': self._docking_pad_live,
            })

    def _poll_combat_survival_monitor(self) -> None:
        if self.engine is None or self._combat_survival_samples.empty():
            return

        _val = self._read_valid_state

        docked_now = _val('vehicle.docked') is True
        supercruise_now = _val('flight.supercruise') is True
        hardpoints_raw = _val('controls.hardpoints')
        hardpoints_now = hardpoints_raw if isinstance(hardpoints_raw, bool) else None
        verbosity = getattr(self.controller, 'verbosity', 'normal') if self.controller is not None else 'normal'
        hud_snap = (
            self.provider.latest_hud_snapshot(max_age_s=2.5)
            if isinstance(self.provider, UIProvider)
            else None
        )

        all_alerts: list[tuple[str, int, str]] = []
        while not self.stop.is_set() and not self._combat_survival_samples.empty():
            try:
                combat_snap, survival_snap = self._combat_survival_samples.get_nowait()
            except Exception:
                break
            alerts = self.combat_survival_monitor.update(
                combat_snap=combat_snap,
                survival_snap=survival_snap,
                hud_snap=hud_snap,
                docked=docked_now,
                supercruise=supercruise_now,
                hardpoints=hardpoints_now,
                verbosity=verbosity,
                bindings=self.bindings,
                suppress_reloading=bool(hardpoints_now is True or getattr(self, '_cached_combat_context_active', False)),
            )
            if alerts:
                all_alerts.extend(alerts)
        if all_alerts:
            ordered = sorted(all_alerts, key=lambda item: -item[1])
            seen_txt: list[str] = []
            for txt, _p, _k in ordered:
                if txt not in seen_txt:
                    seen_txt.append(txt)
            combined_text = '. '.join(seen_txt)
            msg = self.engine.make_message(
                combined_text, ordered[0][1], f'{ordered[0][2]}:{time.monotonic_ns()}', scope='status',
            )
            self.deliver([msg])
            self.record('system', 'combat_survival_alert', {
                'alerts': [{'text': t0, 'priority': p0, 'key': k0} for t0, p0, k0 in ordered],
                'combined_text': combined_text,
            })

    def _resolve_tactical_loadout_and_cone(self, combat_snap, *, now_m: float):
        engine = self.engine
        eng_dict = getattr(engine, '__dict__', None)
        is_real_engine = isinstance(engine, AccessibilityEngine)
        mod_method_ok = (not is_real_engine) or (type(engine).companion_snapshot is _ORIG_COMPANION_SNAPSHOT)
        lo_method_ok = (not is_real_engine) or (type(engine).loadout_modules is _ORIG_LOADOUT_MODULES)
        use_direct_mod = (
            mod_method_ok
            and isinstance(eng_dict, dict)
            and isinstance(eng_dict.get('_companion_snapshots'), Mapping)
            and 'companion_snapshot' not in eng_dict
        )
        use_direct_lo = (
            lo_method_ok
            and isinstance(eng_dict, dict)
            and isinstance(eng_dict.get('_loadout_modules'), (list, tuple))
            and 'loadout_modules' not in eng_dict
        )
        hp_sig = (
            tuple(
                (
                    getattr(wp, 'name', None),
                    bool(getattr(wp, 'tracking', False)),
                    getattr(wp, 'status_code', None) == 19,
                )
                for wp in (getattr(combat_snap, 'hardpoints', None) or ())
            )
            if combat_snap is not None
            else ()
        )
        cache = getattr(self, '_tactical_loadout_cache', None)
        if use_direct_mod and use_direct_lo:
            mod_snap = eng_dict['_companion_snapshots'].get('ModulesInfo')
            mod_payload = mod_snap if isinstance(mod_snap, Mapping) else getattr(mod_snap, 'payload', None)
            mod_list = mod_payload.get('Modules') if isinstance(mod_payload, Mapping) else None
            mod_sig = (
                id(mod_snap) if mod_snap is not None else 0,
                len(mod_list) if isinstance(mod_list, (list, tuple)) else -1,
            )
            lo_raw = eng_dict['_loadout_modules']
            lo_sig = (id(lo_raw), len(lo_raw), tuple(id(m) for m in lo_raw))
            if (
                isinstance(cache, tuple)
                and len(cache) == 6
                and cache[0] is engine
                and cache[1] == 'direct'
                and cache[2] == mod_sig
                and cache[3] == lo_sig
            ):
                cached_defense = cache[4]
                cached_cone_sig, cached_cone = cache[5]
                if cached_cone_sig == hp_sig:
                    return cached_cone, cached_defense[0], cached_defense[1]
                cone = resolve_firing_cone_deg(
                    combat_snap,
                    modules_info=mod_payload,
                    loadout_modules=lo_raw,
                )
                self._tactical_loadout_cache = (
                    engine, 'direct', mod_sig, lo_sig, cached_defense, (hp_sig, cone),
                )
                return cone, cached_defense[0], cached_defense[1]
            defense = detect_defense_modules(mod_payload, loadout_modules=lo_raw)
            cone = resolve_firing_cone_deg(
                combat_snap,
                modules_info=mod_payload,
                loadout_modules=lo_raw,
            )
            self._tactical_loadout_cache = (
                engine, 'direct', mod_sig, lo_sig, defense, (hp_sig, cone),
            )
            return cone, defense[0], defense[1]

        if (
            isinstance(cache, tuple)
            and len(cache) == 6
            and cache[0] is engine
            and cache[1] == 'getter'
            and (now_m - cache[2]) < 0.5
        ):
            mod_payload, lo_mods = cache[3]
            cached_defense = cache[4]
            cached_cone_sig, cached_cone = cache[5]
            if cached_cone_sig == hp_sig:
                return cached_cone, cached_defense[0], cached_defense[1]
            cone = resolve_firing_cone_deg(
                combat_snap,
                modules_info=mod_payload,
                loadout_modules=lo_mods,
            )
            self._tactical_loadout_cache = (
                engine, 'getter', cache[2], (mod_payload, lo_mods), cached_defense, (hp_sig, cone),
            )
            return cone, cached_defense[0], cached_defense[1]

        mod_snap = engine.companion_snapshot('ModulesInfo') if hasattr(engine, 'companion_snapshot') else None
        mod_payload = mod_snap if isinstance(mod_snap, Mapping) else getattr(mod_snap, 'payload', None)
        lo_mods = engine.loadout_modules() if callable(getattr(engine, 'loadout_modules', None)) else None
        defense = detect_defense_modules(mod_payload, loadout_modules=lo_mods)
        cone = resolve_firing_cone_deg(
            combat_snap,
            modules_info=mod_payload,
            loadout_modules=lo_mods,
        )
        self._tactical_loadout_cache = (
            engine, 'getter', now_m, (mod_payload, lo_mods), defense, (hp_sig, cone),
        )
        return cone, defense[0], defense[1]

    def _poll_combat_tactical_monitor(self) -> None:
        """Evaluate Phase 2A tactical combat cues, firing range/cone cache, and instant SFX."""
        mon = getattr(self, 'combat_tactical_monitor', None)
        if self.engine is None or mon is None:
            return

        _val = getattr(self, '_read_valid_state', None)
        if not callable(_val):
            _val = lambda sid: state_entry_value(self.engine.read_state(sid))

        docked_now = _val('vehicle.docked') is True
        landed_now = _val('vehicle.landed') is True
        supercruise_now = _val('flight.supercruise') is True
        gui_focus_now = _val('navigation.gui_focus')
        dash_open_now = bool(self.dashboard_gate is not None and self.dashboard_gate.is_open)
        if docked_now or landed_now or supercruise_now:
            mon.reset()
            self._tactical_loadout_cache = None
            flags = getattr(self, '_cached_flight_flags', None)
            if isinstance(flags, dict):
                flags['combat_in_range'] = False
                flags['native_locked'] = False
            return

        # Skip tactical alerts when Pause / Exit menu overlays cockpit or radar snapshot is hidden/stale
        # (Elite keeps Status.json GuiFocus == 0 in Esc Pause Menu while pausing radar updates).
        now_m = time.monotonic()
        rad_snap = getattr(self, '_latest_radar_snap', None)
        rad_ts = float(getattr(self, '_latest_radar_snap_mono', 0.0) or 0.0)
        if (
            rad_snap is None
            or not getattr(rad_snap, 'visible', False)
            or rad_ts <= 0.0
            or (now_m - rad_ts) > 2.5
        ):
            mon.no_reading()
            return
        provider = getattr(self, 'provider', None)
        if provider is not None and getattr(provider, 'has_active_ui_context', lambda: False)():
            return

        combat_snap = provider.latest_combat_snapshot(max_age_s=2.5) if isinstance(provider, UIProvider) else None
        hud_snap = provider.latest_hud_snapshot(max_age_s=2.5) if isinstance(provider, UIProvider) else None

        flags = self._refresh_flight_flags_cache()
        was_in_range = bool(flags.get('combat_in_range', False))
        t_dist_txt = getattr(hud_snap, 'target_distance', None) if hud_snap is not None else None
        if not t_dist_txt and rad_snap is not None:
            td_m = getattr(rad_snap, 'targeted_distance_m', None)
            if not isinstance(td_m, bool) and isinstance(td_m, (int, float)) and math.isfinite(td_m) and td_m >= 0.0:
                from ..star_avoidance import format_radar_distance
                t_dist_txt = format_radar_distance(float(td_m)) or None
        in_range, _rng_reason, _dist_m = evaluate_combat_range(
            combat_snap,
            target_distance_text=t_dist_txt,
            was_in_range=was_in_range,
        )

        cone, has_scb, has_heatsink = self._resolve_tactical_loadout_and_cone(
            combat_snap,
            now_m=now_m,
        )

        flags['combat_in_range'] = in_range
        flags['firing_cone_enter_deg'] = cone.enter_deg
        flags['firing_cone_exit_deg'] = cone.exit_deg
        flags['native_locked'] = cone.native_locked

        last_dec = getattr(self, '_last_beacon_mode_decision', None)
        has_hostile, _has_armed, target_is_ship, _target_is_hostile = self._radar_combat_flags()
        hardpoints_now = flags.get('hardpoints', False)
        in_danger_now = flags.get('in_danger', False)
        combat_active = bool(
            (last_dec is not None and getattr(last_dec, 'is_combat', False))
            or has_hostile
            or (target_is_ship and (hardpoints_now or in_danger_now))
        )

        latest_cmp = (
            self._resolve_live_compass_snapshot(
                provider.latest_compass_snapshot(max_age_s=1.5),
                allow_radar_fallback=True,
            )
            if isinstance(provider, UIProvider)
            else None
        )
        cmp_is_target = bool(latest_cmp is not None and getattr(latest_cmp, 'source', None) == 'radar_target')
        journal_target_val = _val('target.locked')
        journal_target_active = (journal_target_val is not None)
        scooping = is_scoop_reading(latest_cmp) and bool(getattr(latest_cmp, 'active', False))
        scoop_m = scoop_target_distance_m(latest_cmp)
        if scoop_m is not None and scoop_m <= PROXIMITY_ONLY_MAX_M:
            self._scoop_target_close_at = now_m
        t_locked = bool(
            target_is_ship
            or scooping
            or (journal_target_val is True)
            or (latest_cmp is not None and getattr(latest_cmp, 'source', None) == 'radar_target')
        )
        t_name = (
            getattr(hud_snap, 'target_name', None)
            or _val('target.pilot')
            or _val('target.ship')
            or (getattr(latest_cmp, 'target_name', None) if t_locked and cmp_is_target else None)
        )
        t_legal = getattr(hud_snap, 'legal_plate_text', None) if hud_snap is not None else None
        t_shield = (
            getattr(hud_snap, 'target_shield_pct', None)
            if (hud_snap is not None and getattr(hud_snap, 'target_shield_pct', None) is not None)
            else _val('target.shield_percent')
        )
        t_hull = (
            getattr(hud_snap, 'target_hull_text', None)
            if (hud_snap is not None and getattr(hud_snap, 'target_hull_text', None) is not None)
            else _val('target.hull_percent')
        )
        ship_snap_fn = getattr(self, '_latest_ship_state_snapshot', None)
        ship_snap = ship_snap_fn() if callable(ship_snap_fn) else None
        ship_def = None
        if ship_snap is not None:
            raw_cap = getattr(ship_snap, 'captured_mono', 0.0)
            cap_mono = (
                float(raw_cap)
                if (not isinstance(raw_cap, bool) and isinstance(raw_cap, (int, float)) and math.isfinite(raw_cap))
                else 0.0
            )
            if cap_mono <= 0.0 or (now_m - cap_mono) <= 6.0:
                ship_def = getattr(ship_snap, 'defence', None)

        def _own_vital_pct(hud_raw, def_attr: str, state_id: str):
            parsed = _parse_pct(hud_raw)
            if parsed is not None:
                return parsed
            if ship_def is not None:
                raw_d = getattr(ship_def, def_attr, None)
                if not isinstance(raw_d, bool) and isinstance(raw_d, (int, float)) and math.isfinite(raw_d) and 0.0 <= raw_d <= 100.0:
                    return float(raw_d)
            return _val(state_id)

        own_shield_pct = _own_vital_pct(
            getattr(hud_snap, 'shield_text', None) if hud_snap is not None else None,
            'shield_percent',
            'vehicle.shield',
        )
        own_hull_pct = _own_vital_pct(
            getattr(hud_snap, 'hull_text', None) if hud_snap is not None else None,
            'hull_percent',
            'vehicle.hull',
        )
        own_shields_up = _val('vehicle.shields_up')
        if own_shields_up is None and ship_def is not None:
            def_up = getattr(ship_def, 'shields_up', None)
            if isinstance(def_up, bool):
                own_shields_up = def_up
        hud_heat_parsed = _parse_pct(getattr(hud_snap, 'heat_text', None)) if hud_snap is not None else None
        own_heat_pct = hud_heat_parsed if hud_heat_parsed is not None else self._fresh_heat_pct()
        weapon_low_power = bool(
            combat_snap is not None
            and any(getattr(w, 'status_code', None) == 8 for w in (getattr(combat_snap, 'hardpoints', None) or ()))
        )
        weapon_out_of_range = bool(
            combat_snap is not None
            and any(getattr(w, 'status_code', None) == 6 for w in (getattr(combat_snap, 'hardpoints', None) or ()))
        )

        active_faults: tuple[str, ...] = ()
        sc_mon = getattr(self, 'ship_computer_monitor', None)
        if sc_mon is not None and hasattr(sc_mon, 'runtime_module_faults'):
            active_faults = tuple(
                fault.strip()
                for fault in sc_mon.runtime_module_faults()
                if isinstance(fault, str) and fault.strip()
            )

        verbosity = getattr(self.controller, 'verbosity', 'normal') if self.controller is not None else 'normal'
        res = mon.update(
            now=time.monotonic(),
            combat_active=combat_active,
            target_locked=t_locked,
            target_name=t_name,
            target_legal_text=t_legal,
            journal_target_active=journal_target_active,
            target_in_front=(getattr(latest_cmp, 'in_front', None) if t_locked and cmp_is_target else None),
            target_off_axis_deg=(getattr(latest_cmp, 'off_axis_deg', None) if t_locked and cmp_is_target else None),
            target_distance_text=t_dist_txt,
            target_shield_pct=t_shield,
            target_hull_pct=t_hull,
            own_shields_up=own_shields_up,
            own_shield_pct=own_shield_pct,
            own_hull_pct=own_hull_pct,
            own_heat_pct=own_heat_pct,
            overheating=(_val('warning.overheating') is True),
            hardpoints=hardpoints_now,
            mass_locked=(_val('flight.mass_locked') is True),
            pips=_val('controls.pips'),
            weapon_low_power=weapon_low_power,
            weapon_out_of_range=weapon_out_of_range,
            has_scb=has_scb,
            has_heatsink=has_heatsink,
            critical_module_damaged=active_faults,
            bindings=self.bindings,
            verbosity=verbosity,
        )

        if now_m - getattr(self, '_scoop_target_close_at', -1e9) <= COLLECTED_GRACE_S:
            res.alerts[:] = [a for a in res.alerts if a[2] != 'combat:target_lost']

        combat_audio = getattr(self, 'combat_audio', None)
        if combat_audio is not None and combat_audio.enabled and res.sfx_events:
            for sfx_key in res.sfx_events:
                combat_audio.play_sfx(sfx_key)

        allow_speech = (gui_focus_now in (None, 0) and not dash_open_now)
        if res.alerts and allow_speech:
            msgs = [
                self.engine.make_message(text, prio, f'{key}:{time.monotonic_ns()}', scope='status')
                for text, prio, key in res.alerts
            ]
            self.deliver(msgs)
            self.record('system', 'combat_tactical_alert', {
                'alerts': [{'text': t0, 'priority': p0, 'key': k0} for t0, p0, k0 in res.alerts],
                'sfx': list(res.sfx_events),
                'cone': {'enter': cone.enter_deg, 'mount': cone.mount_kind, 'source': cone.source},
            })
