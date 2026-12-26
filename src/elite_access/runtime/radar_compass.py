"""Live 3D radar-to-compass synthesis and provider telemetry sample callbacks."""
from __future__ import annotations

import math
import threading
import time

from ..combat_arbiter import (
    GIMBAL_CONE_ENTER_DEG,
    GIMBAL_CONE_EXIT_DEG,
    evaluate_beacon_mode,
    select_hostile_emitters,
)
from ..combat_audio import compute_crosshair_state, compute_pursuit_elevation_state
from ..destination import current_destination
from ..i18n import pick
from ..state_catalog import state_entry_value
from ..ui import UIProvider


class RadarCompassMixin:
    """Mixin synthesizing live compass snapshots from radar/Scaleform and ingesting provider callbacks."""

    _SHIP_AFFILIATIONS: tuple[str, ...] = (
        'hostile_red',
        'armed_orange',
        'neutral_orange',
        'ally_green',
        'wing_blue',
    )

    def _fresh_hud_target_meta(self, *, max_age_s: float = 3.0, from_callback: bool = False) -> tuple[str | None, str | None]:
        """Return fresh ``(target_name, target_distance)`` from HUD telemetry or engine state."""
        tname: str | None = None
        tdist: str | None = None
        provider = getattr(self, 'provider', None)
        if isinstance(provider, UIProvider):
            hud = provider.latest_hud_snapshot(max_age_s=max_age_s)
            if hud is not None:
                raw_n = getattr(hud, 'target_name', None)
                if isinstance(raw_n, str) and raw_n.strip():
                    tname = raw_n.strip()
                raw_d = getattr(hud, 'target_distance', None)
                if isinstance(raw_d, str) and raw_d.strip():
                    tdist = raw_d.strip()
        if tname is None:
            owner_tid = getattr(self, '_owner_thread_id', None)
            if from_callback or (owner_tid is not None and threading.get_ident() != owner_tid):
                cached_name = getattr(self, '_cached_engine_target_name', None)
                if isinstance(cached_name, str) and cached_name.strip():
                    tname = cached_name.strip()
            elif self.engine is not None:
                for sid in ('target.pilot', 'target.ship'):
                    t_val = self._read_valid_state(sid)
                    if isinstance(t_val, str) and t_val.strip():
                        tname = t_val.strip()
                        break
        return tname, tdist

    def _sync_latest_radar_from_provider(self, *, max_age_s: float = 2.5) -> None:
        """Pull fresh radar snapshot from UIProvider, preserving its real capture timestamp."""
        provider = getattr(self, 'provider', None)
        if not isinstance(provider, UIProvider):
            return
        now_m = time.monotonic()
        rad = None
        rad_mono = now_m
        ts_fn = getattr(provider, 'latest_radar_snapshot_with_timestamp', None)
        if callable(ts_fn):
            pair = ts_fn(max_age_s=max_age_s)
            if pair is not None:
                rad, rad_ns = pair
                age_s = max(0.0, (time.monotonic_ns() - rad_ns) / 1e9)
                rad_mono = max(0.0, now_m - age_s)
        else:
            rad = provider.latest_radar_snapshot(max_age_s=max_age_s)
        if rad is None or not getattr(rad, 'visible', False):
            self._latest_radar_snap = None
            self._latest_radar_snap_mono = 0.0
            self._latest_radar_target_pos = None
            self._latest_radar_target_mono = 0.0
            return
        self._latest_radar_snap = rad
        self._latest_radar_snap_mono = rad_mono
        tpos = getattr(rad, 'targeted_position', None)
        if tpos is not None:
            self._latest_radar_target_pos = tpos
            self._latest_radar_target_mono = rad_mono
        else:
            self._latest_radar_target_pos = None
            self._latest_radar_target_mono = 0.0

    def _radar_lock_key_hint(self) -> str | None:
        cycle_k = self._format_bound_action_key('CycleNextTarget')
        ahead_k = self._format_bound_action_key('SelectTarget')
        if cycle_k and ahead_k and cycle_k != ahead_k:
            return pick(f'{cycle_k} 또는 {ahead_k}', f'{cycle_k} or {ahead_k}')
        return cycle_k or ahead_k or None

    def _build_radar_target_compass_snapshot(self, base_snap=None, *, max_age_s: float = 2.5, from_callback: bool = False):
        """Synthesize a live 360-deg CompassSnapshot from RadarRenderSystem +0x168 target bracket.

        Replaces the frozen 2D CargoScoop edge-exit vector when a targeted canister/material leaves
        the narrow ~35-deg scoop cone, and enables 3D beacon tracking of targeted normal-space objects.
        """
        tpos = getattr(self, '_latest_radar_target_pos', None)
        ts = float(getattr(self, '_latest_radar_target_mono', 0.0) or 0.0)
        if tpos is None or ts <= 0.0 or (time.monotonic() - ts) > max_age_s:
            return None
        from native.radar_bridge import radar_local_to_compass_vector
        from native.scaleform.models import CompassSnapshot
        is_scoop = bool(base_snap is not None and getattr(base_snap, 'source', None) == 'cargo_scoop')
        now_m = time.monotonic()
        rad_cur = getattr(self, '_latest_radar_snap', None)
        rad_ts = float(getattr(self, '_latest_radar_snap_mono', 0.0) or 0.0)
        fresh_rad = rad_cur if (rad_cur is not None and rad_ts > 0.0 and (now_m - rad_ts) <= max_age_s) else None

        aim_pos = tpos
        if not is_scoop and fresh_rad is not None:
            lp = getattr(fresh_rad, 'lead_position', None)
            if (
                isinstance(lp, (tuple, list))
                and len(lp) == 3
                and all(not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v) for v in lp)
                and float(lp[2]) > 0.0
                and self._is_combat_context_active(from_callback=from_callback)
            ):
                aim_pos = (float(lp[0]), float(lp[1]), float(lp[2]))
        vec, az_deg, el_deg, off_deg, in_front, aligned = radar_local_to_compass_vector(
            aim_pos[0], aim_pos[1], aim_pos[2],
        )
        tname = getattr(base_snap, 'target_name', None) if base_snap is not None else None
        tdist = getattr(base_snap, 'target_distance', None) if base_snap is not None else None
        if not is_scoop and (not tname or not tdist):
            try:
                hud_name, hud_dist = self._fresh_hud_target_meta(max_age_s=3.5, from_callback=from_callback)
            except TypeError:
                hud_name, hud_dist = self._fresh_hud_target_meta(max_age_s=3.5)
            tname = tname or hud_name
            tdist = tdist or hud_dist
        if not is_scoop and not tdist and fresh_rad is not None:
            td_m = getattr(fresh_rad, 'targeted_distance_m', None)
            if not isinstance(td_m, bool) and isinstance(td_m, (int, float)) and math.isfinite(td_m) and td_m >= 0.0:
                from ..star_avoidance import format_radar_distance
                tdist = format_radar_distance(float(td_m)) or None
        return CompassSnapshot(
            active=True,
            in_front=in_front,
            prev_dir=(1 if in_front else 3),
            raw_x=int(round(aim_pos[0] * 1000.0)),
            raw_y=int(round(aim_pos[1] * 1000.0)),
            vector=vec,
            azimuth_deg=az_deg,
            elevation_deg=el_deg,
            off_axis_deg=off_deg,
            aligned=aligned,
            validated=True,
            source=('cargo_scoop' if is_scoop else 'radar_target'),
            scoop_in_range=(False if is_scoop else None),
            scoop_out_of_cone=(bool(getattr(base_snap, 'scoop_out_of_cone', False)) if is_scoop else False),
            scoop_warning=(getattr(base_snap, 'scoop_warning', None) if is_scoop else None),
            target_name=tname,
            target_distance=tdist,
        )

    def _is_supercruise_active(self, *, from_callback: bool = False) -> bool:
        provider = getattr(self, 'provider', None)
        if isinstance(provider, UIProvider):
            pair = provider.latest_native_status_dict(max_age_s=6.0)
            if isinstance(pair, tuple) and pair and isinstance(pair[0], dict):
                flags = pair[0].get('Flags')
                if type(flags) is int:
                    return bool(flags & (1 << 4))
            elif isinstance(pair, dict):
                flags = pair.get('Flags')
                if type(flags) is int:
                    return bool(flags & (1 << 4))
        owner_tid = getattr(self, '_owner_thread_id', None)
        cached_flags = getattr(self, '_cached_flight_flags', None)
        engine = getattr(self, 'engine', None)
        read_val = getattr(self, '_read_valid_state', None)
        if (
            from_callback
            or (owner_tid is not None and threading.get_ident() != owner_tid)
            or engine is None
            or not callable(read_val)
        ):
            if isinstance(cached_flags, dict) and 'supercruise' in cached_flags:
                return bool(cached_flags['supercruise'])
            return bool(getattr(self, '_cached_supercruise_active', False))
        return read_val('flight.supercruise') is True

    def _build_radar_contact_compass_snapshot(self, *, max_age_s: float = 2.5, from_callback: bool = False):
        """Synthesize a live 360-deg CompassSnapshot for the highest-priority unlocked ship on radar."""
        rad = getattr(self, '_latest_radar_snap', None)
        ts = float(getattr(self, '_latest_radar_snap_mono', 0.0) or 0.0)
        now_m = time.monotonic()
        if rad is None or not getattr(rad, 'visible', False) or ts <= 0.0 or (now_m - ts) > max_age_s:
            self._last_radar_contact_sig = None
            return None
        blips = tuple(getattr(rad, 'blips', ()) or ())
        candidates = [b for b in blips if getattr(b, 'affiliation', None) in self._SHIP_AFFILIATIONS]
        if self._is_supercruise_active(from_callback=from_callback):
            # In supercruise with no locked target, never hijack the 3D beacon onto ambient
            # unlocked neutral/friendly NPC traffic (prevents rapid blip flip-flop oscillations).
            candidates = [b for b in candidates if getattr(b, 'affiliation', None) == 'hostile_red']
        if not candidates:
            self._last_radar_contact_sig = None
            return None

        from native.radar_bridge import blip_sort_distance, radar_local_to_compass_vector
        from native.scaleform.models import CompassSnapshot

        def _tier(b) -> int:
            aff = getattr(b, 'affiliation', '')
            if aff == 'hostile_red':
                return 0
            if aff == 'armed_orange' or getattr(b, 'hardpoints', False):
                return 1
            if aff == 'neutral_orange':
                return 2
            return 3

        def _prio(b):
            return (_tier(b), blip_sort_distance(b))

        best = min(candidates, key=_prio)
        # Apply angular/distance hysteresis so two comparable unlocked ships never oscillate.
        prev_sig = getattr(self, '_last_radar_contact_sig', None)
        if len(candidates) >= 2 and isinstance(prev_sig, tuple) and len(prev_sig) == 3:
            prev_vec, prev_tier, prev_mono = prev_sig
            if (now_m - float(prev_mono)) <= 3.0:
                sticky = None
                sticky_dot = 0.80
                for cand in candidates:
                    if _tier(cand) != prev_tier:
                        continue
                    cvec = radar_local_to_compass_vector(float(cand.x), float(cand.y), float(cand.z))[0]
                    dot = cvec[0] * prev_vec[0] + cvec[1] * prev_vec[1] + cvec[2] * prev_vec[2]
                    if dot >= sticky_dot:
                        sticky_dot = dot
                        sticky = cand
                if sticky is not None and sticky is not best:
                    best_t, sticky_t = _tier(best), _tier(sticky)
                    if best_t >= sticky_t:
                        b_dm = getattr(best, 'distance_m', None)
                        s_dm = getattr(sticky, 'distance_m', None)
                        both_m = (
                            not isinstance(b_dm, bool) and isinstance(b_dm, (int, float)) and b_dm > 0
                            and not isinstance(s_dm, bool) and isinstance(s_dm, (int, float)) and s_dm > 0
                        )
                        if both_m:
                            significantly_closer = float(b_dm) <= float(s_dm) * 0.80
                        else:
                            significantly_closer = blip_sort_distance(best) <= (blip_sort_distance(sticky) - 0.15)
                        if not significantly_closer:
                            best = sticky

        vec, az_deg, el_deg, off_deg, in_front, aligned = radar_local_to_compass_vector(
            float(best.x), float(best.y), float(best.z),
        )
        self._last_radar_contact_sig = (vec, _tier(best), now_m)
        aff = getattr(best, 'affiliation', '')
        if aff == 'hostile_red':
            lbl = pick('미잠금 적대 함선', 'Unlocked hostile ship')
        elif aff == 'armed_orange' or getattr(best, 'hardpoints', False):
            lbl = pick('미잠금 무장 함선', 'Unlocked armed ship')
        else:
            lbl = pick('미잠금 함선', 'Unlocked ship')
        best_dm = getattr(best, 'distance_m', None)
        best_dist_txt = None
        if not isinstance(best_dm, bool) and isinstance(best_dm, (int, float)) and math.isfinite(best_dm) and best_dm >= 0.0:
            from ..star_avoidance import format_radar_distance
            best_dist_txt = format_radar_distance(float(best_dm)) or None
        return CompassSnapshot(
            active=True,
            in_front=in_front,
            prev_dir=(1 if in_front else 3),
            raw_x=int(round(float(best.x) * 1000.0)),
            raw_y=int(round(float(best.y) * 1000.0)),
            vector=vec,
            azimuth_deg=az_deg,
            elevation_deg=el_deg,
            off_axis_deg=off_deg,
            aligned=aligned,
            validated=True,
            source='radar_contact',
            target_name=lbl,
            target_distance=best_dist_txt,
        )

    def _is_combat_context_active(self, *, from_callback: bool = False) -> bool:
        owner_tid = getattr(self, '_owner_thread_id', None)
        engine = getattr(self, 'engine', None)
        read_val = getattr(self, '_read_valid_state', None)
        if (
            from_callback
            or (owner_tid is not None and threading.get_ident() != owner_tid)
            or engine is None
            or not callable(read_val)
        ):
            cached_flags = getattr(self, '_cached_flight_flags', None)
            if isinstance(cached_flags, dict) and ('hardpoints' in cached_flags or 'in_danger' in cached_flags):
                return bool(cached_flags.get('hardpoints', False) or cached_flags.get('in_danger', False))
            return bool(getattr(self, '_cached_combat_context_active', False))
        for sid in ('controls.hardpoints', 'warning.danger'):
            if read_val(sid) is True:
                return True
        return False

    def _should_override_location_pointer_with_radar(self, snapshot, contact_snap, *, from_callback: bool = False) -> bool:
        """Detect stale/frozen tutorial LocationPointer when a live combat/ship radar contact is active."""
        if snapshot is None or getattr(snapshot, 'source', None) != 'location_pointer' or contact_snap is None:
            return False
        # Active moving arrow (aligned=False) on a real non-combat waypoint stays authoritative.
        if not getattr(snapshot, 'aligned', False):
            return False
        combat_active = self._is_combat_context_active(from_callback=from_callback)
        rad = getattr(self, '_latest_radar_snap', None)
        has_armed_or_hostile = bool(
            rad is not None
            and any(
                getattr(b, 'affiliation', None) in ('hostile_red', 'armed_orange')
                or getattr(b, 'hardpoints', False)
                for b in (getattr(rad, 'blips', ()) or ())
            )
        )
        if combat_active or has_armed_or_hostile:
            return True
        return False

    def _is_beacon_tracking_active(self) -> bool:
        """Return True when either manual or seamless post-jump 3D beacon tracking is active."""
        return bool(
            getattr(self, '_manual_beacon_enabled', False)
            or getattr(self, '_seamless_beacon_auto_active', False)
        )

    def _resolve_live_compass_snapshot(
        self,
        snapshot,
        *,
        allow_radar_fallback: bool = False,
        from_callback: bool = False,
    ):
        if snapshot is not None and getattr(snapshot, 'source', None) == 'cargo_scoop' and getattr(snapshot, 'scoop_out_of_cone', False):
            live_rad = self._build_radar_target_compass_snapshot(snapshot, from_callback=from_callback)
            if live_rad is not None:
                return live_rad
        radar_allowed = bool(allow_radar_fallback or self._is_beacon_tracking_active())
        if not radar_allowed:
            return snapshot

        flags = getattr(self, '_cached_flight_flags', None)
        if not isinstance(flags, dict):
            flags = {}
        in_nav_locked_phase = bool(
            flags.get('supercruise', False)
            or flags.get('fsd_jump', False)
            or flags.get('glide_mode', False)
            or flags.get('docked', False)
            or flags.get('landed', False)
            or flags.get('interdicted', False)
        )
        if not in_nav_locked_phase:
            has_h, _has_a, target_is_ship, target_is_hostile = self._radar_combat_flags()
            scoop_on = bool(flags.get('cargo_scoop', False))
            hardpoints_on = bool(flags.get('hardpoints', False))
            in_danger_on = bool(flags.get('in_danger', False))
            # In normal-space combat (e.g. RES / Nav Beacon / pirate ambush near a station),
            # a locked combat ship (or remaining unlocked hostile while hardpoints stay deployed)
            # takes priority over a background route/station compass.
            if not (scoop_on and getattr(snapshot, 'source', None) == 'cargo_scoop'):
                if target_is_ship and (hardpoints_on or target_is_hostile or in_danger_on):
                    live_rad = self._build_radar_target_compass_snapshot(None, from_callback=from_callback)
                    if live_rad is not None:
                        return live_rad
                elif hardpoints_on and has_h and not scoop_on:
                    live_contact = self._build_radar_contact_compass_snapshot(from_callback=from_callback)
                    if live_contact is not None:
                        return live_contact

        is_inactive = (snapshot is None or not getattr(snapshot, 'active', False))
        is_loc_ptr = bool(snapshot is not None and getattr(snapshot, 'source', None) == 'location_pointer')
        if is_inactive or is_loc_ptr:
            live_rad = self._build_radar_target_compass_snapshot(None, from_callback=from_callback)
            if live_rad is not None:
                self._last_radar_contact_sig = None
                return live_rad
            live_contact = self._build_radar_contact_compass_snapshot(from_callback=from_callback)
            if live_contact is not None and (
                is_inactive or self._should_override_location_pointer_with_radar(
                    snapshot, live_contact, from_callback=from_callback,
                )
            ):
                return live_contact
        return snapshot

    def _refresh_flight_flags_cache(self) -> dict:
        """Snapshot scalar flight/combat flags on the main thread for lock-free callback reads."""
        prev = getattr(self, '_cached_flight_flags', None)
        base = dict(prev) if isinstance(prev, dict) else {}
        engine = getattr(self, 'engine', None)
        if engine is None:
            self._cached_flight_flags = base
            return base

        read_val = getattr(self, '_read_valid_state', None)
        if not callable(read_val):
            read_val = lambda sid: state_entry_value(engine.read_state(sid))

        def _bool_state(state_id: str) -> bool:
            return read_val(state_id) is True

        base['supercruise'] = _bool_state('flight.supercruise')
        base['fsd_jump'] = _bool_state('flight.fsd_jump')
        base['glide_mode'] = _bool_state('flight.glide_mode')
        base['docked'] = _bool_state('vehicle.docked')
        base['landed'] = _bool_state('vehicle.landed')
        base['interdicted'] = _bool_state('warning.interdicted')
        base['cargo_scoop'] = _bool_state('controls.cargo_scoop')
        base['hardpoints'] = _bool_state('controls.hardpoints')
        base['hud_analysis_mode'] = _bool_state('controls.hud_analysis_mode')
        base['in_danger'] = _bool_state('warning.danger')
        self._cached_flight_flags = base
        self._cached_supercruise_active = bool(base['supercruise'])
        self._cached_combat_context_active = bool(base['hardpoints'] or base['in_danger'])
        return base

    def _radar_combat_flags(self) -> tuple[bool, bool, bool, bool]:
        """Return ``(has_hostile, has_armed, target_is_ship, target_is_hostile)`` from fresh radar."""
        rad = getattr(self, '_latest_radar_snap', None)
        ts = float(getattr(self, '_latest_radar_snap_mono', 0.0) or 0.0)
        if rad is None or not getattr(rad, 'visible', False) or ts <= 0.0 or (time.monotonic() - ts) > 3.0:
            return (False, False, False, False)
        blips = tuple(getattr(rad, 'blips', None) or ())
        has_hostile = False
        has_armed = False
        target_is_ship = False
        target_is_hostile = False
        for b in blips:
            aff = getattr(b, 'affiliation', '')
            hp = bool(getattr(b, 'hardpoints', False))
            if aff == 'hostile_red':
                has_hostile = True
            if hp or aff in ('hostile_red', 'armed_orange'):
                has_armed = True
            if getattr(b, 'targeted', False):
                if aff in self._SHIP_AFFILIATIONS:
                    target_is_ship = True
                if aff == 'hostile_red':
                    target_is_hostile = True
        return (has_hostile, has_armed, target_is_ship, target_is_hostile)

    def _push_effective_compass_to_assists(
        self,
        effective,
        *,
        from_callback: bool = False,
        enqueue_speech: bool = True,
    ) -> None:
        self._latest_raw_compass_snap = effective
        self._latest_raw_compass_snap_mono = time.monotonic() if effective is not None else 0.0
        self._latest_scoop_reference = (effective, time.monotonic())
        flags = getattr(self, '_cached_flight_flags', None)
        if not isinstance(flags, dict):
            flags = {}
        has_hostile, has_armed, target_is_ship, target_is_hostile = self._radar_combat_flags()
        eff_src = getattr(effective, 'source', None) if effective is not None else None
        eff_active = bool(effective is not None and getattr(effective, 'active', False))
        eff_in_front = bool(effective is not None and getattr(effective, 'in_front', False))

        prev_decision = getattr(self, '_last_beacon_mode_decision', None)
        decision = evaluate_beacon_mode(
            supercruise=bool(flags.get('supercruise', False)),
            fsd_jump=bool(flags.get('fsd_jump', False)),
            glide_mode=bool(flags.get('glide_mode', False)),
            docked=bool(flags.get('docked', False)),
            landed=bool(flags.get('landed', False)),
            interdicted=bool(flags.get('interdicted', False)),
            docking_computer=bool(getattr(self, '_docking_computer_active', False)),
            cargo_scoop=bool(flags.get('cargo_scoop', False)),
            hardpoints=bool(flags.get('hardpoints', False)),
            hud_analysis_mode=bool(flags.get('hud_analysis_mode', False)),
            in_danger=bool(flags.get('in_danger', False)),
            compass_source=eff_src,
            compass_active=eff_active,
            compass_in_front=eff_in_front,
            target_is_hostile=target_is_hostile,
            radar_has_hostile=has_hostile,
            radar_has_armed=has_armed,
            radar_target_is_ship=target_is_ship,
            in_range=bool(flags.get('combat_in_range', False)),
            mining_sonar_enabled=bool(getattr(self, '_mining_sonar_enabled', False)),
            in_planetary_ring=bool(getattr(self, '_mining_sonar_in_ring', False)),
        )
        self._last_beacon_mode_decision = decision
        mining_sonar = getattr(self, 'mining_sonar', None)
        if mining_sonar is not None:
            mining_sonar.update_context(arbiter_allows=decision.allow_mining_sonar)

        combat_audio = getattr(self, 'combat_audio', None)
        combat_audio_ready = bool(combat_audio is not None and combat_audio.enabled)

        sb = getattr(self, 'spatial_beacon', None)
        if sb is not None and hasattr(sb, 'set_combat_state'):
            yield_now = (decision.mode == 'combat_crosshair' and combat_audio_ready)
            pursuit_now = (
                decision.mode == 'combat_pursuit'
                or (decision.mode == 'combat_crosshair' and not combat_audio_ready)
            )
            sb.set_combat_state(
                pursuit=pursuit_now,
                yield_to_crosshair=yield_now,
            )

        if combat_audio is not None:
            if decision.allow_crosshair and eff_active:
                cone_enter = float(flags.get('firing_cone_enter_deg', GIMBAL_CONE_ENTER_DEG))
                cone_exit = float(flags.get('firing_cone_exit_deg', GIMBAL_CONE_EXIT_DEG))
                native_locked = bool(flags.get('native_locked', False))
                ch_state = compute_crosshair_state(
                    azimuth_deg=float(getattr(effective, 'azimuth_deg', 0.0)),
                    elevation_deg=float(getattr(effective, 'elevation_deg', 0.0)),
                    off_axis_deg=float(getattr(effective, 'off_axis_deg', 180.0)),
                    in_front=eff_in_front,
                    in_range=True,
                    cone_enter_deg=cone_enter,
                    cone_exit_deg=cone_exit,
                    was_locked=bool(getattr(self, '_last_crosshair_locked', False)),
                    native_locked=native_locked,
                )
                self._last_crosshair_locked = ch_state.locked
                combat_audio.update_crosshair(ch_state)
            elif decision.mode == 'combat_pursuit' and eff_active and eff_in_front:
                self._last_crosshair_locked = False
                p_state = compute_pursuit_elevation_state(
                    azimuth_deg=float(getattr(effective, 'azimuth_deg', 0.0)),
                    elevation_deg=float(getattr(effective, 'elevation_deg', 0.0)),
                    in_front=True,
                )
                combat_audio.update_crosshair(p_state if p_state.phase == 'crosshair' else None)
            else:
                self._last_crosshair_locked = False
                combat_audio.update_crosshair(None)

            if decision.allow_hostile_soundscape:
                combat_audio.update_hostiles(select_hostile_emitters(getattr(self, '_latest_radar_snap', None)))
            else:
                combat_audio.update_hostiles(())

        eval_fn = getattr(self, '_evaluate_enhanced_beacon', None)
        if not decision.is_combat and callable(eval_fn) and getattr(self, 'enhanced_router', None) is not None:
            try:
                sol = eval_fn(
                    compass_snap=effective,
                    enqueue_speech=enqueue_speech,
                    from_callback=from_callback,
                    beacon_mode_decision=decision,
                )
            except TypeError:
                sol = eval_fn(
                    compass_snap=effective,
                    enqueue_speech=enqueue_speech,
                    from_callback=from_callback,
                )
            if sol is not None:
                return

        if decision.is_combat:
            if sb is not None and hasattr(sb, 'set_duck_scale'):
                sb.set_duck_scale(1.0)
            if prev_decision is None or not getattr(prev_decision, 'is_combat', False):
                reset_cd = getattr(self, '_reset_turn_countdown', None)
                if callable(reset_cd):
                    reset_cd(drain_speech=True)

        if sb is not None:
            sb.update_compass(None if decision.is_mining else effective)

        ca = getattr(self, 'compass_align', None)
        if ca is not None:
            # Strict A-option guard: compass_align ONLY runs when the arbiter allows navigation alignment.
            if decision.allow_compass_align and eff_src not in ('radar_target', 'radar_contact'):
                ca.update_compass(effective)
            else:
                ca.update_compass(None)

    def _on_compass_sample(
        self,
        snapshot,
        *,
        from_callback: bool = True,
        enqueue_speech: bool = True,
    ) -> None:
        self._last_compass_snap = snapshot
        is_scoop_ooc = bool(
            snapshot is not None
            and getattr(snapshot, 'source', None) == 'cargo_scoop'
            and getattr(snapshot, 'scoop_out_of_cone', False)
        )
        if is_scoop_ooc:
            self._last_scoop_out_of_cone_snap = snapshot
            self._last_scoop_out_of_cone_mono = time.monotonic()
            self._last_compass_was_inactive = False
        else:
            self._last_scoop_out_of_cone_snap = None
            self._last_scoop_out_of_cone_mono = 0.0
            self._last_compass_was_inactive = bool(snapshot is None or not getattr(snapshot, 'active', False))
        effective = self._resolve_live_compass_snapshot(snapshot, from_callback=from_callback)
        try:
            self._push_effective_compass_to_assists(
                effective,
                from_callback=from_callback,
                enqueue_speech=enqueue_speech,
            )
        except TypeError:
            self._push_effective_compass_to_assists(effective)

    def _on_orbital_sample(self, snapshot) -> None:
        if self.horizon_beacon is not None:
            self.horizon_beacon.update_orbital(snapshot)
        active = bool(snapshot is not None and getattr(snapshot, 'active', False))
        pitch_deg = getattr(snapshot, 'pitch_deg', None) if active else None
        pitch_val = float(pitch_deg) if isinstance(pitch_deg, (int, float)) else None
        self._orbital_hud_live = active
        self._last_orbital_pitch_deg = pitch_val
        compass_align = self.compass_align
        if compass_align is not None:
            compass_align.update_context(
                orbital_active=active,
                orbital_pitch_deg=pitch_val,
            )
        self._orbital_samples.put(snapshot)

    def _on_docking_sample(self, snapshot) -> None:
        docking_granted = bool(getattr(self, '_docking_granted_active', False))
        effective_snap = snapshot if docking_granted else None
        if self.docking_beacon is not None:
            self.docking_beacon.update_pad(effective_snap)
        self._docking_pad_live = bool(
            docking_granted and snapshot is not None and getattr(snapshot, 'active', False)
        )
        self._docking_samples.put(snapshot)

    def _on_combat_survival_sample(self, combat_snap, survival_snap) -> None:
        self._combat_survival_samples.put((combat_snap, survival_snap))

    def _on_collision_sample(self, snapshot) -> None:
        self._latest_collision_snap = snapshot
        self._latest_collision_snap_mono = time.monotonic() if snapshot is not None else 0.0
        feed_pose = getattr(self, '_feed_mining_sonar_pose', None)
        if callable(feed_pose):
            feed_pose(snapshot, from_callback=True)
        self._collision_samples.put(snapshot)

    def _on_radar_sample(self, snapshot) -> None:
        if self.post_jump_avoidance is not None:
            self.post_jump_avoidance.update_radar(snapshot)
        now_m = time.monotonic()
        rad_visible = bool(snapshot is not None and getattr(snapshot, 'visible', False))
        if rad_visible:
            self._latest_radar_snap = snapshot
            self._latest_radar_snap_mono = now_m
        else:
            self._latest_radar_snap = None
            self._latest_radar_snap_mono = 0.0
        tpos = getattr(snapshot, 'targeted_position', None) if rad_visible else None
        if tpos is not None:
            self._latest_radar_target_pos = tpos
            self._latest_radar_target_mono = now_m
        else:
            self._latest_radar_target_pos = None
            self._latest_radar_target_mono = 0.0

        self._radar_samples.put(snapshot)

        ooc_snap = getattr(self, '_last_scoop_out_of_cone_snap', None)
        ooc_ts = float(getattr(self, '_last_scoop_out_of_cone_mono', 0.0) or 0.0)
        if tpos is not None and ooc_snap is not None and (now_m - ooc_ts) <= 1.5:
            live_cmp = self._build_radar_target_compass_snapshot(ooc_snap, from_callback=True)
            if live_cmp is not None:
                try:
                    self._push_effective_compass_to_assists(live_cmp, from_callback=True)
                except TypeError:
                    self._push_effective_compass_to_assists(live_cmp)
            return

        if self._is_beacon_tracking_active():
            in_sc = self._is_supercruise_active(from_callback=True)
            if not in_sc:
                last_cmp = getattr(self, '_last_compass_snap', None)
                last_dec = getattr(self, '_last_beacon_mode_decision', None)
                has_h, _has_a, tgt_ship, _tgt_h = self._radar_combat_flags()
                was_combat = bool(last_dec is not None and getattr(last_dec, 'is_combat', False))
                if (
                    tgt_ship
                    or has_h
                    or was_combat
                    or getattr(self, '_last_compass_was_inactive', False)
                    or (last_cmp is not None and getattr(last_cmp, 'source', None) == 'location_pointer')
                ):
                    resolved = self._resolve_live_compass_snapshot(last_cmp, from_callback=True)
                    if resolved is not None or was_combat:
                        try:
                            self._push_effective_compass_to_assists(resolved, from_callback=True)
                        except TypeError:
                            self._push_effective_compass_to_assists(resolved)
        elif (
            bool(getattr(self, '_mining_sonar_enabled', False))
            and bool(getattr(self, '_mining_sonar_in_ring', False))
        ):
            re_eval = getattr(self, '_refresh_mining_arbiter_from_callback', None)
            if callable(re_eval):
                re_eval()

    def _fresh_heat_pct(self, *, max_age_s: float = 10.0) -> float | None:
        ship_snap = self._latest_ship_state_snapshot()
        if ship_snap is not None:
            hp = getattr(ship_snap, 'best_heat_percent', None)
            if not isinstance(hp, bool) and isinstance(hp, (int, float)) and math.isfinite(hp):
                raw_cap = getattr(ship_snap, 'captured_mono', 0.0)
                cap_mono = (
                    float(raw_cap)
                    if (not isinstance(raw_cap, bool) and isinstance(raw_cap, (int, float)) and math.isfinite(raw_cap))
                    else 0.0
                )
                if cap_mono <= 0.0 or (time.monotonic() - cap_mono) <= max_age_s:
                    return float(hp)
        val = getattr(self, '_latest_heat_pct', None)
        ts = float(getattr(self, '_latest_heat_pct_mono', 0.0) or 0.0)
        if not isinstance(val, (int, float)) or ts <= 0.0:
            return None
        if (time.monotonic() - ts) > max_age_s:
            return None
        return float(val)

    def _latest_orbital_snapshot(self):
        if isinstance(self.provider, UIProvider):
            return (
                self.provider.latest_orbital_snapshot(max_age_s=4.0, full_only=True)
                or self.provider.latest_orbital_snapshot(max_age_s=2.0, full_only=False)
            )
        return None

    def _latest_ui_root_snapshot(self):
        if isinstance(self.provider, UIProvider):
            return self.provider.latest_ui_root_snapshot(max_age_s=10.0)
        return None

    def _latest_ship_state_snapshot(self):
        if isinstance(self.provider, UIProvider):
            return self.provider.latest_ship_state_snapshot(max_age_s=6.0)
        return None

    def _latest_data_flow_snapshot(self):
        if isinstance(self.provider, UIProvider):
            return self.provider.latest_data_flow_snapshot(max_age_s=15.0)
        return None

    def query_data_flow(self, domain: str):
        if isinstance(self.provider, UIProvider):
            return self.provider.query_data_flow(domain, max_age_s=15.0)
        return None

    def _latest_universe_snapshot(self):
        if isinstance(self.provider, UIProvider):
            return self.provider.latest_universe_snapshot(max_age_s=15.0)
        return None

    def query_universe(self, domain: str):
        if isinstance(self.provider, UIProvider):
            return self.provider.query_universe(domain, max_age_s=15.0)
        return None

    def _recent_destination_name(self) -> str | None:
        destination, known = current_destination(self)
        if destination is not None or known:
            return destination.name if destination is not None else None
        df_loc = self.query_data_flow('location_route')
        if df_loc is not None and getattr(df_loc, 'destination_name', ''):
            return df_loc.destination_name
        dest_val = self._read_valid_state('navigation.destination')
        if isinstance(dest_val, str) and dest_val.strip():
            return dest_val
        return None
