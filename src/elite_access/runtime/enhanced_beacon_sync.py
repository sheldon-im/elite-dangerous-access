"""Thread-safe Enhanced 3D Beacon routing, collider soundscape, and turn countdown mixin."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import is_dataclass, replace
import math
import threading
import time
from typing import Any

from native.core.location_types import is_planetary_body_target_type, is_surface_target_type
from native.core.compass_geometry import COMPASS_ALIGN_ENTER_DEG

from ..celestial_safety import FlightPhase, TargetIntent
from ..enhanced_beacon import (
    ColliderSoundscapeEngine,
    GuidedBeaconSolution,
    is_self_targeted_star,
    parse_speed_lookahead_scale,
    ship_angular_speed_deg_s,
)
from ..enhanced_beacon.ring_speech import RingSpeechMonitor
from ..i18n import pick
from ..planetary_geometry import is_in_orbital_cruise_band
from ..planetary_monitor import is_body_self_target
from ..scoop_target_filter import (
    ScoopTargetFilter,
    filter_collector_limpet_collision,
    fresh_scoop_reference,
    is_scoop_reading,
)
from ..ui import UIProvider
from .celestial_safety_sync import _reset_celestial_safety_state, evaluate_celestial_safety

SCANNER_PICTURE_S = 2.5
SAY_BLIND_S = 4.0
POST_JUMP_SPEECH_QUIET_S = 4.0


_HORIZONTAL_POLE_MIN_NORM = 0.25


def _flatten_compass_horizontal(cmp_snap: Any) -> Any:
    """Clamp downward CompassSnapshot pitch onto the horizontal plane (vz=0).

    Leaves level/upward vectors (``vz >= 0``) untouched so overhead targets
    keep accurate 3D elevation guidance, and stabilizes near-nadir poles
    (horizontal norm < ``0.25``) to straight-ahead instead of amplifying noise.
    """
    if cmp_snap is None or not getattr(cmp_snap, 'active', False) or not is_dataclass(cmp_snap):
        return cmp_snap
    vec = getattr(cmp_snap, 'vector', None)
    if not isinstance(vec, (tuple, list)) or len(vec) != 3:
        return cmp_snap
    vx, vy, vz = float(vec[0]), float(vec[1]), float(vec[2])
    if not (math.isfinite(vx) and math.isfinite(vy) and math.isfinite(vz)):
        return cmp_snap
    if vz >= 0.0:
        return cmp_snap
    horiz = math.hypot(vx, vy)
    if horiz >= _HORIZONTAL_POLE_MIN_NORM:
        nx, ny = vx / horiz, vy / horiz
    else:
        nx, ny = 0.0, 1.0
    az_deg = math.degrees(math.atan2(nx, ny))
    in_front = ny >= 0.0
    aligned = in_front and abs(az_deg) <= COMPASS_ALIGN_ENTER_DEG
    return replace(
        cmp_snap,
        vector=(nx, ny, 0.0),
        azimuth_deg=az_deg,
        elevation_deg=0.0,
        off_axis_deg=abs(az_deg),
        in_front=in_front,
        aligned=aligned,
    )


class EnhancedBeaconSyncMixin:
    """Mixin coordinating EnhancedBeaconRouter, ColliderSoundscapeEngine, and TurnCountdownMonitor."""

    def _ensure_collider_soundscape_locked(self) -> ColliderSoundscapeEngine | None:
        """Create or return ColliderSoundscapeEngine. Caller must hold ``_enhanced_lock``."""
        stop_ev = getattr(self, 'stop', None)
        if stop_ev is not None and stop_ev.is_set():
            return None
        if not getattr(self, '_proximity_audio_enabled', True):
            return None
        snd = getattr(self, 'collider_soundscape', None)
        if snd is None:
            snd = ColliderSoundscapeEngine(enabled=True)
            self.collider_soundscape = snd
        elif (
            getattr(snd, 'enabled', True) is False
            and callable(getattr(snd, 'set_enabled', None))
            and not snd.status().get('backend_error')
        ):
            snd.set_enabled(True)
        return snd

    def _ensure_collider_soundscape(self) -> ColliderSoundscapeEngine | None:
        enh_lock = getattr(self, '_enhanced_lock', None)
        if enh_lock is not None:
            with enh_lock:
                return self._ensure_collider_soundscape_locked()
        return self._ensure_collider_soundscape_locked()

    def _play_collider_impact(self, *, intensity: float = 1.0) -> None:
        if not getattr(self, '_proximity_audio_enabled', True):
            return
        if getattr(self, 'engine', None) is None:
            return
        ctx = self._snapshot_enhanced_context(from_callback=False)
        in_game_now = bool(ctx.get('in_game', True))
        fsd_jump_now = bool(ctx.get('fsd_jump', False) or getattr(self, '_hyperspace_jump_in_progress', False))
        docked_now = bool(ctx['docked'])
        supercruise_now = bool(ctx['supercruise'])
        docking_comp_now = bool(ctx.get('docking_computer', False))
        gui_focus_now = ctx['gui_focus']
        dash_open_now = bool(ctx['dash_open'])
        is_fg_now = bool(ctx['is_fg'])
        cockpit_clear = in_game_now and not fsd_jump_now and not docked_now and gui_focus_now in (None, 0) and not dash_open_now and is_fg_now
        if not cockpit_clear or (docking_comp_now and not supercruise_now):
            return
        enh_lock = getattr(self, '_enhanced_lock', None)
        if enh_lock is not None:
            with enh_lock:
                snd = self._ensure_collider_soundscape_locked()
                if snd is None:
                    return
                sol = getattr(self, '_latest_enhanced_solution', None)
                pos = sol.primary_collider_position if sol is not None else None
        else:
            snd = self._ensure_collider_soundscape_locked()
            if snd is None:
                return
            sol = getattr(self, '_latest_enhanced_solution', None)
            pos = sol.primary_collider_position if sol is not None else None
        snd.update_context(
            docked=docked_now,
            gui_focus=gui_focus_now,
            dashboard_open=dash_open_now,
            foreground=is_fg_now,
        )
        snd.play_impact(pos, intensity=intensity)

    def _note_turn_countdown_manual_read(self) -> None:
        enh_lock = getattr(self, '_enhanced_lock', None)
        countdown = getattr(self, 'turn_countdown', None)
        if countdown is None:
            return
        if enh_lock is not None:
            with enh_lock:
                countdown.note_manual_read()
        else:
            countdown.note_manual_read()

    def _reset_turn_countdown(self, *, drain_speech: bool = False) -> None:
        enh_lock = getattr(self, '_enhanced_lock', None)
        countdown = getattr(self, 'turn_countdown', None)
        if enh_lock is not None:
            with enh_lock:
                if countdown is not None:
                    countdown.reset()
        elif countdown is not None:
            countdown.reset()
        if drain_speech:
            q = getattr(self, '_enhanced_speech_queue', None)
            if q is not None:
                self._drain_queue(q)

    def _forget_scoop_canister(self) -> None:
        """Stop ignoring obstacles that fit the last canister. The beacon reads this on another thread."""
        stored = getattr(self, '_latest_scoop_reference', None)
        if (
            getattr(self, '_scoop_filter_beacon', None) is None
            and getattr(self, '_scoop_filter_alerts', None) is None
            and getattr(self, '_scoop_filter_computer', None) is None
            and not is_scoop_reading(stored[0] if stored else None)
        ):
            return
        with getattr(self, '_enhanced_lock', None) or nullcontext():
            self._latest_scoop_reference = None
            self._scoop_filter_beacon = self._scoop_filter_alerts = self._scoop_filter_computer = None

    def _reset_enhanced_beacon_state(
        self,
        *,
        close_soundscape: bool = False,
        clear_seamless: bool = False,
        keep_jump_arrival: bool = False,
    ) -> None:
        enh_lock = getattr(self, '_enhanced_lock', None)
        snd_to_close: ColliderSoundscapeEngine | None = None
        should_disable_auto = False

        def _do_reset() -> None:
            nonlocal snd_to_close, should_disable_auto
            snd = getattr(self, 'collider_soundscape', None)
            if close_soundscape:
                if snd is not None:
                    snd_to_close = snd
                    self.collider_soundscape = None
            else:
                if snd is not None:
                    snd.update_colliders(())
                sb = getattr(self, 'spatial_beacon', None)
                if sb is not None:
                    sb.set_duck_scale(1.0)

            router = getattr(self, 'enhanced_router', None)
            if router is not None:
                router.reset()
            _reset_celestial_safety_state(self, reset_bypass=bool(close_soundscape or clear_seamless))
            countdown = getattr(self, 'turn_countdown', None)
            if countdown is not None:
                countdown.reset()
            if (rsm := getattr(self, 'ring_speech_monitor', None)) is not None:
                rsm.reset()
            self._latest_enhanced_solution = None
            self._latest_raw_compass_snap = self._latest_scoop_reference = None
            self._latest_raw_compass_snap_mono = 0.0
            self._scoop_filter_beacon = self._scoop_filter_alerts = self._scoop_filter_computer = None
            self._latest_collision_snap = None
            self._latest_collision_snap_mono = 0.0
            self._latest_radar_snap = None
            self._latest_radar_snap_mono = 0.0
            self._last_scanner_picture = None
            self._beacon_blind_since = None
            self._beacon_blind_said = False
            self._last_sc_impact_mono = -1e9
            if not keep_jump_arrival:
                self._last_fsd_jump_arrival_mono = -1e9
            if close_soundscape:
                self._latest_hud_speed_text = None
                self._prev_collision_impact_state = 0
                self._cached_enhanced_ctx = None
            if close_soundscape or clear_seamless:
                was_auto = bool(getattr(self, '_seamless_beacon_auto_active', False))
                self._seamless_beacon_auto_active = False
                if clear_seamless and not close_soundscape and was_auto:
                    should_disable_auto = True

        if enh_lock is not None:
            with enh_lock:
                _do_reset()
        else:
            _do_reset()

        if snd_to_close is not None:
            try:
                snd_to_close.close()
            except Exception:
                pass
        if should_disable_auto and not getattr(self, '_manual_beacon_enabled', False):
            self._last_beacon_mode_decision = None
            self._last_crosshair_locked = False
            combat_audio = getattr(self, 'combat_audio', None)
            if combat_audio is not None:
                combat_audio.set_enabled(False)
                combat_audio.update_crosshair(None)
                combat_audio.update_hostiles(())
            if (
                not getattr(self, '_scoop_auto_beacon_active', False)
                and not getattr(self, '_interdiction_auto_beacon_active', False)
            ):
                sb = getattr(self, 'spatial_beacon', None)
                if sb is not None:
                    if hasattr(sb, 'set_combat_state'):
                        sb.set_combat_state(pursuit=False, yield_to_crosshair=False)
                    if sb.enabled:
                        sb.set_enabled(False)
                ca = getattr(self, 'compass_align', None)
                if ca is not None and not getattr(self, '_escape_align_active', False):
                    ca.set_enabled(False)
                prov = getattr(self, 'provider', None)
                if (
                    isinstance(prov, UIProvider)
                    and not getattr(self, '_escape_align_active', False)
                    and not getattr(self, '_escape_probe_active', False)
                ):
                    prov.set_compass_streaming(False, callback=None)
        q = getattr(self, '_enhanced_speech_queue', None)
        if q is not None:
            self._drain_queue(q)

    def _activate_seamless_beacon(self) -> bool:
        """Auto-enable Enhanced 3D Beacon right after seamless post-jump dethrottle."""
        in_game_fn = getattr(self, '_is_in_game_cockpit', None)
        if callable(in_game_fn) and not in_game_fn():
            return False
        self._ensure_beacon_and_align()
        sb = getattr(self, 'spatial_beacon', None)
        if sb is None:
            return False
        if not sb.enabled:
            sb.set_enabled(True)
        if not sb.enabled or sb.status().get('backend_error'):
            self._seamless_beacon_auto_active = False
            return False
        self._seamless_beacon_auto_active = True
        combat_audio = getattr(self, 'combat_audio', None)
        if combat_audio is not None:
            combat_audio.set_enabled(True)
        ca = getattr(self, 'compass_align', None)
        if ca is not None:
            ca.set_enabled(True)
        prov = getattr(self, 'provider', None)
        if isinstance(prov, UIProvider):
            prov.set_compass_streaming(True, callback=self._on_compass_sample)
        self._last_dashboard_sync_key = None
        self._sync_dashboard_context()
        if getattr(self, 'enhanced_router', None) is not None:
            sync_rad = getattr(self, '_sync_latest_radar_from_provider', None)
            if callable(sync_rad):
                sync_rad(max_age_s=2.5)
            eval_fn = getattr(self, '_evaluate_enhanced_beacon', None)
            if callable(eval_fn):
                eval_fn(enqueue_speech=False)
        return True

    def _should_preserve_escape_vector(
        self,
        *,
        interdicted_now: bool,
        escape_active: bool,
        combat_mode_now: bool = False,
        supercruise_now: bool = False,
        solution: Any | None = None,
        overheating_now: bool = False,
        scooping_now: bool = False,
        heat_pct: float | None = None,
        obscured_now: bool = False,
    ) -> bool:
        """Return True when raw Escape Vector / combat target must bypass star detour."""
        if interdicted_now or combat_mode_now:
            return True
        if not escape_active:
            return False
        is_jump_align = bool(getattr(self, '_escape_align_is_jump', False))
        hot_hazard = bool(
            overheating_now
            or scooping_now
            or obscured_now
            or (
                not isinstance(heat_pct, bool)
                and isinstance(heat_pct, (int, float))
                and math.isfinite(heat_pct)
                and float(heat_pct) >= 68.0
            )
        )
        if (
            is_jump_align
            and supercruise_now
            and solution is not None
            and bool(getattr(solution, 'detour_active', False))
            and getattr(solution, 'detour_kind', None) == 'hazard_star'
            and hot_hazard
        ):
            return False
        return True

    def _snapshot_enhanced_context(self, *, from_callback: bool = False) -> dict[str, Any]:
        owner_tid = getattr(self, '_owner_thread_id', None)
        is_bg = from_callback or (owner_tid is not None and threading.get_ident() != owner_tid)
        if is_bg:
            cached = getattr(self, '_cached_enhanced_ctx', None)
            if isinstance(cached, dict):
                return cached
            return {
                'in_game': False, 'fsd_jump': False, 'docked': False, 'supercruise': False,
                'glide': False, 'overheating': False, 'scooping': False, 'cargo_scoop': False, 'interdicted': False,
                'docking_computer': False, 'supercruise_assist': False, 'gui_focus': 0,
                'dash_open': False, 'is_fg': True, 'system_name': None, 'body_name': None,
                'dest_name': None, 'near_planet': False, 'approach_bid': None, 'dest_bid': None,
                'altitude_m': None, 'planet_radius_m': None,
                'star_bid': None, 'star_name': None, 'sys_addr': None,
                'verbosity': 'normal', 'post_jump_active': False,
            }

        _val = self._read_valid_state
        docked_now = _val('vehicle.docked') is True
        supercruise_now = _val('flight.supercruise') is True
        if not supercruise_now:
            self._supercruise_exit_grace_until_mono = 0.0
        elif time.monotonic() < float(getattr(self, '_supercruise_exit_grace_until_mono', 0.0) or 0.0):
            supercruise_now = False
        glide_now = _val('flight.glide_mode') is True
        overheating_now = _val('warning.overheating') is True
        scooping_now = _val('flight.scooping_fuel') is True
        interdicted_now = _val('warning.interdicted') is True
        sca_now = _val('flight.supercruise_assist') is True
        gui_val = _val('navigation.gui_focus')
        gui_focus_now = gui_val if type(gui_val) is int else None
        dash_gate = getattr(self, 'dashboard_gate', None)
        dash_open_now = bool(dash_gate is not None and dash_gate.is_open)
        is_fg_now = self._is_game_foreground()
        body_name_now = _val('location.body')
        dest_name_now = _val('navigation.destination')
        dest_bid_now = getattr(self, '_status_dest_body_id', None)
        ref_fn = getattr(self, '_refresh_arrival_auto_target_cache', None)
        if callable(ref_fn):
            dest_name_now, dest_bid_now = ref_fn(dest_name_now, dest_bid_now)
        alt_m_val = _val('position.altitude')
        planet_radius_val = _val('position.planet_radius')
        near_planet_now = bool(
            getattr(self, '_orbital_monitor_active', False)
            or getattr(self, '_orbital_hud_live', False)
            or alt_m_val is not None
        )
        ctrl = getattr(self, 'controller', None)
        pja = getattr(self, 'post_jump_avoidance', None)
        in_game_fn = getattr(self, '_is_in_game_cockpit', None)
        vehicle_val = _val('context.vehicle')
        in_game_now = (
            (bool(in_game_fn()) and vehicle_val != 'on_foot')
            if callable(in_game_fn)
            else (vehicle_val in ('ship', 'srv', 'fighter'))
        )
        fsd_jump_now = bool(_val('flight.fsd_jump') is True or getattr(self, '_hyperspace_jump_in_progress', False))
        fuel_m = _val('fuel.main')
        fuel_c = _val('ship.fuel_capacity')
        fuel_pct = (
            max(0.0, min(100.0, (float(fuel_m) / float(fuel_c)) * 100.0))
            if (isinstance(fuel_m, (int, float)) and not isinstance(fuel_m, bool)
                and isinstance(fuel_c, (int, float)) and not isinstance(fuel_c, bool) and fuel_c > 0)
            else None
        )
        ctx = {
            'in_game': in_game_now,
            'fsd_jump': fsd_jump_now,
            'docked': docked_now,
            'landed': _val('vehicle.landed') is True,
            'supercruise': supercruise_now,
            'glide': glide_now,
            'fsd_charging': _val('flight.fsd_charging') is True,
            'sco_active': _val('flight.supercruise_overcharge') is True,
            'overheating': overheating_now,
            'scooping': scooping_now,
            'fuel_pct': fuel_pct,
            'cargo_scoop': _val('controls.cargo_scoop') is True,
            'interdicted': interdicted_now,
            'docking_computer': bool(getattr(self, '_docking_computer_active', False)),
            'supercruise_assist': sca_now,
            'gui_focus': gui_focus_now,
            'dash_open': dash_open_now,
            'is_fg': is_fg_now,
            'system_name': _val('location.system'),
            'body_name': body_name_now,
            'dest_name': dest_name_now,
            'near_planet': near_planet_now,
            'altitude_m': alt_m_val,
            'planet_radius_m': planet_radius_val,
            'near_star': bool(getattr(self, '_star_neighborhood_active', False)) and not near_planet_now,
            'approach_bid': getattr(self, '_current_approach_body_id', None),
            'dest_bid': dest_bid_now,
            'star_bid': getattr(self, '_current_star_body_id', None),
            'star_name': getattr(self, '_current_star_body_name', None),
            'sys_addr': getattr(self, '_current_system_address', None),
            'verbosity': getattr(ctrl, 'verbosity', 'normal') if ctrl is not None else 'normal',
            'post_jump_active': bool(pja is not None and pja.active),
        }
        self._cached_enhanced_ctx = ctx
        return ctx

    def _scanner_picture(self, picture: Any, seen_at: float, now: float) -> Any:
        """Keep the last scanner picture briefly so one missed read cannot clear a detour."""
        if picture is not None:
            self._last_scanner_picture = (picture, seen_at if seen_at > 0.0 else now)
        last = getattr(self, '_last_scanner_picture', None)
        return last[0] if last is not None and now - last[1] <= SCANNER_PICTURE_S else None

    @staticmethod
    def _quiet_solution(compass: Any) -> GuidedBeaconSolution:
        """Silence the beacon without clearing the router's active detour state."""
        quiet = replace(compass, active=False, source='no_scanner') if is_dataclass(compass) else None
        return GuidedBeaconSolution(guided_snapshot=quiet)

    def _note_blind_beacon(self, blind: bool, audible: bool, now: float) -> None:
        """Speak once when an active detour pauses because the scanner cannot be read."""
        if not blind:
            self._beacon_blind_since, self._beacon_blind_said = None, False
        elif audible and not getattr(self, '_beacon_blind_said', False):
            if getattr(self, '_beacon_blind_since', None) is None:
                self._beacon_blind_since = now
            speech = getattr(self, '_enhanced_speech_queue', None)
            if now - self._beacon_blind_since >= SAY_BLIND_S and speech is not None:
                self._beacon_blind_said = True
                speech.put((pick('스캐너 정보 없음, 비콘 멈춤', 'No scanner reading, beacon paused'), 70, 'beacon:no_scanner'))

    def _evaluate_enhanced_beacon(
        self,
        *,
        compass_snap=None,
        enqueue_speech: bool = True,
        from_callback: bool = False,
        beacon_mode_decision=None,
    ):
        """Thread-safe Enhanced 3D Beacon routing, collider soundscape, ducking, and countdown."""
        stop_ev = getattr(self, 'stop', None)
        if stop_ev is not None and stop_ev.is_set():
            return None
        engine = getattr(self, 'engine', None)
        enh_lock = getattr(self, '_enhanced_lock', None)
        router = getattr(self, 'enhanced_router', None)
        if engine is None or enh_lock is None or router is None:
            return None

        owner_tid = getattr(self, '_owner_thread_id', None)
        is_bg = from_callback or (owner_tid is not None and threading.get_ident() != owner_tid)
        ctx = self._snapshot_enhanced_context(from_callback=is_bg)

        in_game_now = bool(ctx.get('in_game', True))
        fsd_jump_now = bool(
            ctx.get('fsd_jump', False)
            or getattr(self, '_hyperspace_jump_in_progress', False)
        )
        docked_now = bool(ctx['docked'])
        supercruise_now = bool(ctx['supercruise'])
        glide_now = bool(ctx['glide'])
        overheating_now = bool(ctx['overheating'])
        scooping_now = bool(ctx['scooping'])
        interdicted_now = bool(ctx.get('interdicted', False))
        docking_comp_now = bool(ctx.get('docking_computer', False))
        sca_now = bool(ctx.get('supercruise_assist', False))
        gui_focus_now = ctx['gui_focus']
        dash_open_now = bool(ctx['dash_open'])
        is_fg_now = bool(ctx['is_fg'])
        body_name_now = ctx['body_name']
        dest_name_now = ctx['dest_name']
        near_planet_now = bool(ctx['near_planet'])
        approach_bid = ctx['approach_bid']
        dest_bid = ctx['dest_bid']
        verbosity = str(ctx.get('verbosity') or 'normal')
        post_jump_active = bool(ctx['post_jump_active'])

        ship_snap = self._latest_ship_state_snapshot()
        ship_physics = getattr(ship_snap, 'physics', None) if ship_snap is not None else None
        nav_target = getattr(ship_snap, 'nav_target', None) if ship_snap is not None else None
        native_speed_ms = getattr(ship_snap, 'best_speed_m_s', None) if ship_snap is not None else None
        sc_bodies_ok = bool(supercruise_now and not docked_now and not bool(ctx.get('landed', False)) and not fsd_jump_now and ship_snap is not None)
        nearby_rings = tuple(getattr(ship_snap, 'nearby_rings', ()) or ()) if sc_bodies_ok else ()
        nearby_bodies = tuple(getattr(ship_snap, 'nearby_bodies', ()) or ()) if sc_bodies_ok else ()

        if not dest_name_now and nav_target is not None and getattr(nav_target, 'target_name', ''):
            dest_name_now = nav_target.target_name
        if not dest_name_now:
            hud_meta_fn = getattr(self, '_fresh_hud_target_meta', None)
            if callable(hud_meta_fn):
                try:
                    hud_name, _hud_dist = hud_meta_fn(max_age_s=6.0, from_callback=is_bg)
                except TypeError:
                    hud_name, _hud_dist = hud_meta_fn(max_age_s=6.0)
                if hud_name:
                    dest_name_now = hud_name
        t_code = getattr(nav_target, 'target_type_code', None) if nav_target is not None else None
        t_name_str = str(getattr(nav_target, 'target_type_name', '') or '') if nav_target is not None else ''
        surface_nav_target = bool(
            (isinstance(t_code, int) and not isinstance(t_code, bool) and (
                is_surface_target_type(t_code) or is_planetary_body_target_type(t_code)
            ))
            or t_name_str in ('planet', 'planet_non_landable', 'surface_port', 'surface_settlement', 'surface_or_signal')
        )
        same_body_dest = bool(
            (approach_bid is not None and dest_bid is not None and approach_bid == dest_bid)
            or (
                isinstance(body_name_now, str)
                and isinstance(dest_name_now, str)
                and body_name_now.strip()
                and dest_name_now.strip().casefold() == body_name_now.strip().casefold()
            )
            or surface_nav_target
        )
        body_self_target_now = is_body_self_target(
            body_name=body_name_now,
            destination_name=dest_name_now,
            nav_target=nav_target,
            approach_body_id=approach_bid,
            dest_body_id=dest_bid,
        )
        dest_is_primary_star_now = is_self_targeted_star(
            supercruise=supercruise_now, body_is_planet=near_planet_now,
            nav_target=nav_target, body_name=body_name_now,
            system_name=ctx.get('system_name'), dest_name=dest_name_now, dest_bid=dest_bid,
            current_star_bid=ctx.get('star_bid'), current_star_name=ctx.get('star_name'),
            current_system_address=ctx.get('sys_addr'),
        )
        landing_approach_now = bool(near_planet_now and (glide_now or same_body_dest))
        star_adv = getattr(self, 'star_avoidance', None)
        obscured_now = bool(star_adv is not None and star_adv.is_obscured_armed())
        sc_mon = getattr(self, 'ship_computer_monitor', None)
        now_m = time.monotonic()
        impact_now = bool(
            (sc_mon is not None and sc_mon.recent_impact())
            or (now_m - float(getattr(self, '_last_sc_impact_mono', -1e9))) <= 3.5
        )
        recent_jump_now = bool((now_m - float(getattr(self, '_last_fsd_jump_arrival_mono', -1e9))) <= 35.0)
        post_jump_speech_quiet = bool(
            supercruise_now
            and 0.0 <= (now_m - float(getattr(self, '_last_fsd_jump_arrival_mono', -1e9))) < POST_JUMP_SPEECH_QUIET_S
        )

        with enh_lock:
            if stop_ev is not None and stop_ev.is_set():
                return None
            if not in_game_now or fsd_jump_now:
                self._last_scanner_picture = None
                existing_snd = getattr(self, 'collider_soundscape', None)
                if existing_snd is not None:
                    existing_snd.update_context(
                        docked=docked_now,
                        gui_focus=gui_focus_now,
                        dashboard_open=dash_open_now,
                        foreground=False,
                    )
                    existing_snd.update_colliders(())
                    if not is_bg and isinstance(getattr(self, 'state', None), dict):
                        self.state['collider_soundscape'] = existing_snd.status()
                countdown = getattr(self, 'turn_countdown', None)
                if countdown is not None:
                    countdown.reset()
                if (rsm := getattr(self, 'ring_speech_monitor', None)) is not None:
                    rsm.reset()
                if fsd_jump_now:
                    eq = getattr(self, '_enhanced_speech_queue', None)
                    if eq is not None:
                        self._drain_queue(eq)
                ca = getattr(self, 'compass_align', None)
                if ca is not None:
                    ca.update_compass(None)
                self._latest_enhanced_solution = None
                return None
            raw_cmp = compass_snap if compass_snap is not None else getattr(self, '_latest_raw_compass_snap', None)
            if compass_snap is None and raw_cmp is not None and callable(flt := getattr(self, '_apply_arrival_auto_target_filter', None)):
                raw_cmp = flt(raw_cmp, from_callback=is_bg)
            rad_snap = getattr(self, '_latest_radar_snap', None)
            rad_ts = float(getattr(self, '_latest_radar_snap_mono', 0.0) or 0.0)
            rad_snap = self._scanner_picture(rad_snap, rad_ts, now_m)
            col_snap = getattr(self, '_latest_collision_snap', None)
            col_ts = float(getattr(self, '_latest_collision_snap_mono', 0.0) or 0.0)
            if col_snap is not None and col_ts > 0.0 and (now_m - col_ts) > 2.5:
                col_snap = None
            sb = getattr(self, 'spatial_beacon', None)
            beacon_live = bool(sb is not None and sb.enabled)
            spd_txt = getattr(self, '_latest_hud_speed_text', None)
            fresh_heat = self._fresh_heat_pct()
            sco_now = bool(ctx.get('sco_active', False))
            lookahead_val, _ = parse_speed_lookahead_scale(
                spd_txt,
                supercruise=supercruise_now,
                speed_ms_native=native_speed_ms,
                sco_active=sco_now,
            )
            safety_sit, safety_dec = evaluate_celestial_safety(
                self,
                ctx=ctx,
                ship_snap=ship_snap,
                rad_snap=rad_snap,
                raw_cmp=raw_cmp,
                beacon_live=beacon_live,
                lookahead_scale=lookahead_val,
                obscured_now=obscured_now,
                impact_now=impact_now,
                heat_pct=fresh_heat,
                now_mono=now_m,
                from_callback=is_bg,
                _lock_held=True,
            )
            if not supercruise_now:
                scoop_filter = getattr(self, '_scoop_filter_beacon', None)
                scoop_ref = compass_snap if compass_snap is not None else fresh_scoop_reference(
                    getattr(self, '_latest_scoop_reference', None), now_m)
                if scoop_filter is None and is_scoop_reading(scoop_ref):
                    scoop_filter = self._scoop_filter_beacon = ScoopTargetFilter()
                if scoop_filter is not None:
                    col_snap = scoop_filter.apply(col_snap, scoop_ref, now_m)
                if col_snap is not None and getattr(col_snap, 'proximity_state', 0):
                    uni_fn = getattr(self, '_latest_universe_snapshot', None)
                    col_snap = filter_collector_limpet_collision(
                        col_snap, scoop_open=bool(ctx.get('cargo_scoop')), ship_snap=ship_snap,
                        universe_snap=(uni_fn() if callable(uni_fn) else None),
                        fallback_speed_text=spd_txt, now_mono=now_m,
                    )
            active_detour_kind = getattr(router, 'detour_kind', None)
            is_normal_obstacle_detour = (not supercruise_now and active_detour_kind == 'normal_obstacle')
            sensor_missing = (col_snap is None) if is_normal_obstacle_detour else (False if active_detour_kind == 'ring_approach' else (rad_snap is None))
            blind = (
                sensor_missing
                and not interdicted_now
                and not getattr(self, '_escape_align_active', False)
                and bool(getattr(router, 'leading_around', False))
            )
            eff_landing_approach = bool(
                landing_approach_now
                or safety_sit.target_intent == TargetIntent.SURFACE_LANDING
                or safety_dec.planetary_monitor_owns_presentation
            )
            if glide_now:
                col_snap = None
            solution = self._quiet_solution(raw_cmp) if blind else router.evaluate(
                raw_cmp,
                radar_snap=rad_snap,
                collision_snap=col_snap,
                supercruise=supercruise_now,
                speed_text=spd_txt,
                speed_ms_native=native_speed_ms,
                ship_physics=ship_physics,
                nav_target=nav_target,
                landing_approach=eff_landing_approach,
                body_is_planet=near_planet_now,
                recent_jump_arrival=recent_jump_now,
                near_star=bool(ctx.get('near_star', False)),
                impact=impact_now,
                overheating=overheating_now,
                scooping=scooping_now,
                heat_pct=fresh_heat,
                obscured_armed=obscured_now,
                dest_is_primary_star=dest_is_primary_star_now,
                same_body_dest=same_body_dest,
                arrival_auto_active=bool(getattr(self, '_arrival_auto_target', None) is not None),
                sco_active=sco_now,
                safety_decision=safety_dec,
                safety_situation=safety_sit,
                nearby_rings=nearby_rings, nearby_bodies=nearby_bodies, body_physics=(getattr(ship_snap, 'body_physics', None) if ship_snap is not None else None),
                ring_bypass=bool(getattr(safety_dec, 'bypass_active', False) or str(getattr(self, '_celestial_guard_mode', 'balanced') or 'balanced').strip().casefold() in ('off', 'alert_only') or str(getattr(self, '_beacon_detour_policy', 'auto') or 'auto').strip().casefold() == 'never'), now_mono=now_m,
            )
            self._latest_enhanced_solution = solution
            if not is_bg and isinstance(getattr(self, 'state', None), dict):
                self.state['enhanced_beacon'] = solution.to_record()
            if not is_bg:
                pop_ev = getattr(router, 'pop_transition_events', None)
                rec_fn = getattr(self, 'record', None)
                can_record = callable(rec_fn) and (
                    getattr(self, 'store', None) is not None
                    or 'record' in getattr(self, '__dict__', {})
                )
                if callable(pop_ev) and can_record:
                    for ev in pop_ev():
                        rec_fn('system', 'enhanced_beacon_transition', ev)

            # Resolve combat / interdiction / escape-align isolation before collider chimes & beacon updates
            dec = (
                beacon_mode_decision
                if beacon_mode_decision is not None
                else getattr(self, '_last_beacon_mode_decision', None)
            )
            combat_mode_now = bool(dec is not None and getattr(dec, 'is_combat', False))
            dss_mode_now = bool(
                (dec is not None and getattr(dec, 'reason', None) == 'dss_mode_lock')
                or gui_focus_now == 10
            )
            suppress_whispers = bool(
                combat_mode_now
                or dss_mode_now
                or (dec is not None and getattr(dec, 'suppress_nav_whispers', False))
            )
            escape_active = bool(getattr(self, '_escape_align_active', False))
            preserve_escape_vec = self._should_preserve_escape_vector(
                interdicted_now=interdicted_now,
                escape_active=escape_active,
                combat_mode_now=combat_mode_now,
                supercruise_now=supercruise_now,
                solution=solution,
                overheating_now=overheating_now,
                scooping_now=scooping_now,
                heat_pct=fresh_heat,
                obscured_now=obscured_now,
            )
            guard_mode_now = str(getattr(self, '_celestial_guard_mode', 'balanced') or 'balanced')
            audio_mode_now = str(getattr(self, '_celestial_audio_mode', 'auto') or 'auto')
            clear_chime_audio_ok = bool(
                beacon_live
                and guard_mode_now != 'off'
                and audio_mode_now == 'auto'
                and not safety_dec.bypass_active
                and not safety_dec.planetary_monitor_owns_presentation
                and safety_sit.phase != FlightPhase.SUPERCRUISE_SCA
            )
            play_clear_chime = bool(solution.path_just_cleared and not preserve_escape_vec and clear_chime_audio_ok)
            play_warn_chime = bool(beacon_live and getattr(solution, 'detour_alert_chime', False) and not preserve_escape_vec and not safety_dec.planetary_monitor_owns_presentation)

            # 1. Update 3D collider soundscape (single celestial audio channel arbitration:
            #    only plays celestial audio when SafetyDecision.audio_cue_active is True and
            #    guide beacon is live; otherwise strips celestial colliders cleanly).
            cockpit_clear = (
                in_game_now
                and not docked_now
                and not bool(ctx.get('landed', False))
                and gui_focus_now in (None, 0)
                and not dss_mode_now
                and not dash_open_now
                and is_fg_now
            )
            celestial_audio_ok = bool(
                safety_dec.audio_cue_active
                and not safety_dec.planetary_monitor_owns_presentation
                and beacon_live
            )
            soundscape_allowed = (
                cockpit_clear
                and not glide_now
                and not (docking_comp_now and not supercruise_now)
                and not sca_now
            )
            soundscape_colliders = (
                solution.colliders
                if celestial_audio_ok
                else tuple(c for c in solution.colliders if c.kind not in ('hazard_star', 'planet_body'))
            )
            if getattr(self, '_proximity_audio_enabled', True) and soundscape_allowed and (soundscape_colliders or play_clear_chime or play_warn_chime):
                snd = self._ensure_collider_soundscape_locked()
                if snd is not None:
                    snd.update_context(
                        docked=docked_now,
                        landed=bool(ctx.get('landed', False)),
                        gui_focus=gui_focus_now,
                        dashboard_open=dash_open_now,
                        foreground=is_fg_now,
                        sca_active=sca_now,
                        celestial_audio_allowed=celestial_audio_ok,
                    )
                    snd.update_colliders(soundscape_colliders)
                    if play_clear_chime:
                        snd.play_path_clear_chime()
                    if play_warn_chime and callable(getattr(snd, 'play_detour_warning_chime', None)):
                        snd.play_detour_warning_chime()
                    if not is_bg and isinstance(getattr(self, 'state', None), dict):
                        self.state['collider_soundscape'] = snd.status()
            else:
                existing_snd = getattr(self, 'collider_soundscape', None)
                if existing_snd is not None:
                    existing_snd.update_context(
                        docked=docked_now,
                        landed=bool(ctx.get('landed', False)),
                        gui_focus=gui_focus_now,
                        dashboard_open=dash_open_now,
                        foreground=is_fg_now,
                        sca_active=sca_now,
                        celestial_audio_allowed=celestial_audio_ok,
                    )
                    existing_snd.update_colliders(())
                    if not is_bg and isinstance(getattr(self, 'state', None), dict):
                        self.state['collider_soundscape'] = existing_snd.status()

            # 2. Update 3D guide beacon (preserve Escape Vector / combat target unducked & undeflected)
            effective_cmp = (
                raw_cmp
                if preserve_escape_vec
                else (solution.guided_snapshot if solution.guided_snapshot is not None else raw_cmp)
            )
            auto_pilot_pauses_beacon = bool(sca_now or (docking_comp_now and not supercruise_now))
            alt_ctx = ctx.get('altitude_m')
            rad_ctx = ctx.get('planet_radius_m')
            if not is_bg and callable(getattr(self, '_read_valid_state', None)):
                if alt_ctx is None:
                    alt_ctx = self._read_valid_state('position.altitude')
                if rad_ctx is None:
                    rad_ctx = self._read_valid_state('position.planet_radius')
            in_oc_alt_band = True if alt_ctx is None else is_in_orbital_cruise_band(alt_ctx, rad_ctx)
            orbital_horizontal_only = bool(
                not glide_now
                and not sca_now
                and in_oc_alt_band
                and safety_sit.phase == FlightPhase.ORBITAL_CRUISE
                and (bool(getattr(self, '_orbital_hold_level', False)) or safety_sit.target_obscured)
                and not preserve_escape_vec
                and not solution.detour_active
            )
            beacon_cmp = _flatten_compass_horizontal(effective_cmp) if orbital_horizontal_only else effective_cmp
            eff_cmp_src = getattr(effective_cmp, 'source', None) if effective_cmp is not None else None
            suppress_body_self_normal_beacon = bool(
                not supercruise_now
                and not glide_now
                and not docked_now
                and not bool(ctx.get('landed', False))
                and near_planet_now
                and body_self_target_now
                and not combat_mode_now
                and not preserve_escape_vec
                and not solution.detour_active
                and eff_cmp_src in ('compass', None, '')
            )
            mining_mode_now = bool(dec is not None and getattr(dec, 'is_mining', False))
            if sb is not None:
                sb.set_duck_scale(1.0 if preserve_escape_vec else solution.beacon_duck_scale)
                if mining_mode_now or dss_mode_now or auto_pilot_pauses_beacon or suppress_body_self_normal_beacon:
                    sb.update_compass(None)
                elif not (combat_mode_now and compass_snap is None):
                    sb.update_compass(
                        beacon_cmp,
                        suppress_lock_chime=(False if preserve_escape_vec else solution.detour_active),
                    )

            # 3. Update CompassAlignAssist (preserve interdiction suspension, escape vector, & pure-audio combat)
            ca = getattr(self, 'compass_align', None)
            if ca is not None:
                allow_align = True if dec is None else bool(getattr(dec, 'allow_compass_align', True))
                eff_src = getattr(effective_cmp, 'source', None) if effective_cmp is not None else None
                if combat_mode_now or dss_mode_now or (not allow_align and not escape_active) or eff_src in ('radar_target', 'radar_contact'):
                    ca.update_compass(None)
                elif auto_pilot_pauses_beacon or suppress_body_self_normal_beacon:
                    ca.update_context(suspended=True, glide_mode=glide_now)
                    ca.update_compass(None)
                elif escape_active and preserve_escape_vec:
                    ca.update_context(suspended=(post_jump_active or interdicted_now or sca_now), glide_mode=glide_now)
                    ca.update_compass(raw_cmp)
                elif solution.detour_active or (escape_active and not preserve_escape_vec):
                    ca.update_context(suspended=True, glide_mode=glide_now)
                    ca.update_compass(None)
                else:
                    veh_now = getattr(self, '_cached_vehicle_ctx', None)
                    if not from_callback and callable(getattr(self, '_read_valid_state', None)):
                        owner_tid = getattr(self, '_owner_thread_id', None)
                        if owner_tid is None or threading.get_ident() == owner_tid:
                            v_live = self._read_valid_state('context.vehicle')
                            if isinstance(v_live, str):
                                veh_now = v_live
                    if veh_now in ('srv', 'on_foot'):
                        ca.update_context(suspended=True, glide_mode=glide_now)
                        ca.update_compass(None)
                    else:
                        star_blocks = bool(getattr(self, '_star_blocks_forward_path', False)) and supercruise_now
                        ca.update_context(suspended=(post_jump_active or interdicted_now or star_blocks or sca_now), glide_mode=glide_now)
                        ca.update_compass(beacon_cmp)

            self._note_blind_beacon(blind, cockpit_clear and beacon_live and not suppress_whispers and enqueue_speech, now_m)

            # 4. SafetyDecision transitions + real-time turning countdown (delivered on main thread)
            eq = getattr(self, '_enhanced_speech_queue', None)
            if (
                enqueue_speech
                and cockpit_clear
                and not suppress_whispers
                and not preserve_escape_vec
                and not safety_dec.planetary_monitor_owns_presentation
                and safety_dec.speech_event
                and eq is not None
            ):
                s_txt = safety_dec.speech_text()
                s_key = (safety_dec.speech_event, int(safety_dec.tier), s_txt)
                if s_txt and s_key != getattr(self, '_last_celestial_speech_key', None):
                    self._last_celestial_speech_key = s_key
                    eq.put((s_txt, int(safety_dec.speech_priority or 60), f'safety:{safety_dec.speech_event}'))
            elif not safety_dec.speech_event:
                self._last_celestial_speech_key = None

            ring_mon = self.ring_speech_monitor = getattr(self, 'ring_speech_monitor', None) or RingSpeechMonitor()
            ring_nav_allowed = bool(
                beacon_live
                and not preserve_escape_vec
                and not auto_pilot_pauses_beacon
                and not safety_dec.planetary_monitor_owns_presentation
                and int(getattr(safety_dec, 'tier', 0) or 0) < 3
                and not getattr(safety_dec, 'override_beacon_target', False)
                and not getattr(safety_dec, 'bypass_active', False)
            )
            ring_active = bool(
                ring_nav_allowed
                and (
                    solution.detour_kind == 'ring_approach'
                    or (solution.detour_kind is None and getattr(solution, 'ring_stage', None) == 'direct' and solution.path_just_cleared)
                    or ring_mon.has_pending_transition
                )
            )
            ring_can_speak = bool(enqueue_speech and cockpit_clear and not suppress_whispers and not post_jump_speech_quiet)
            if not ring_active:
                ring_mon.reset()
            elif ring_can_speak and eq is not None:
                if (ring_cue := ring_mon.update(solution, verbosity=verbosity, now_mono=now_m, can_speak=True)) is not None:
                    eq.put(ring_cue)
            else:
                ring_mon.update(solution, verbosity=verbosity, now_mono=now_m, can_speak=False)

            orbital_dive_horizontal_countdown = bool(
                not glide_now
                and not sca_now
                and in_oc_alt_band
                and safety_sit.phase == FlightPhase.ORBITAL_CRUISE
                and not bool(getattr(self, '_orbital_hold_level', False))
                and not safety_sit.target_obscured
                and not preserve_escape_vec
                and not solution.detour_active
            )
            countdown_cmp = _flatten_compass_horizontal(beacon_cmp) if orbital_dive_horizontal_countdown else beacon_cmp
            cd_path_clear = False if (preserve_escape_vec or safety_dec.planetary_monitor_owns_presentation) else solution.path_just_cleared
            countdown = getattr(self, 'turn_countdown', None)
            if auto_pilot_pauses_beacon or suppress_body_self_normal_beacon:
                if countdown is not None:
                    countdown.reset()
            elif (
                enqueue_speech
                and cockpit_clear
                and beacon_live
                and not suppress_whispers
                and (countdown_cmp is not None or cd_path_clear)
            ):
                if countdown is not None:
                    sol_reason = getattr(solution, 'detour_reason', None)
                    cd_danger = bool(
                        not preserve_escape_vec and solution.detour_entered
                        and sol_reason in ('thermal', 'impact', 'ultra_close')
                    )
                    if post_jump_speech_quiet and not cd_path_clear and not cd_danger:
                        countdown.reset()
                    else:
                        cue = countdown.update(
                            countdown_cmp,
                            detour_active=(False if preserve_escape_vec else solution.detour_active),
                            detour_kind=(None if preserve_escape_vec else solution.detour_kind),
                            detour_reason=(None if preserve_escape_vec else sol_reason),
                            detour_entered=(False if preserve_escape_vec else solution.detour_entered),
                            path_just_cleared=cd_path_clear,
                            detour_slew_converged=bool(getattr(safety_dec, 'detour_slew_converged', False)),
                            suppress_detour_transitions=True,
                            verbosity=verbosity,
                            angular_speed_deg_s=ship_angular_speed_deg_s(ship_physics),
                        )
                        if cue is not None and eq is not None:
                            eq.put(cue)
            return solution

    def _drain_enhanced_speech(self) -> None:
        engine = getattr(self, 'engine', None)
        q = getattr(self, '_enhanced_speech_queue', None)
        if engine is None or q is None or q.empty():
            return
        sb = getattr(self, 'spatial_beacon', None)
        dash_gate = getattr(self, 'dashboard_gate', None)
        gui_val = self._read_valid_state('navigation.gui_focus')
        last_dec = getattr(self, '_last_beacon_mode_decision', None)
        combat_suppress = bool(
            last_dec is not None
            and (getattr(last_dec, 'is_combat', False) or getattr(last_dec, 'suppress_nav_whispers', False))
        )
        in_game_fn = getattr(self, '_is_in_game_cockpit', None)
        vehicle_val = self._read_valid_state('context.vehicle')
        in_game_now = (
            (bool(in_game_fn()) and vehicle_val != 'on_foot')
            if callable(in_game_fn)
            else True
        )
        fsd_jump_now = bool(
            self._read_valid_state('flight.fsd_jump') is True
            or getattr(self, '_hyperspace_jump_in_progress', False)
        )
        can_speak_base = bool(
            in_game_now
            and not fsd_jump_now
            and not combat_suppress
            and not (dash_gate is not None and dash_gate.is_open)
            and not (type(gui_val) is int and gui_val != 0)
            and self._is_game_foreground()
        )
        beacon_on = bool(sb is not None and sb.enabled)
        if not can_speak_base:
            self._drain_queue(q)
            return
        stop_ev = getattr(self, 'stop', None)
        latest_by_kind: list[tuple[str, int, str]] = []
        while not (stop_ev is not None and stop_ev.is_set()) and not q.empty():
            try:
                item = q.get_nowait()
            except Exception:
                break
            if item is not None:
                if beacon_on or str(item[2]).startswith('safety:'):
                    latest_by_kind.append(item)
        if not latest_by_kind:
            return
        post_jump_speech_quiet = bool(
            self._read_valid_state('flight.supercruise') is True
            and 0.0 <= (time.monotonic() - float(getattr(self, '_last_fsd_jump_arrival_mono', -1e9))) < POST_JUMP_SPEECH_QUIET_S
        )
        if post_jump_speech_quiet:
            latest_by_kind = [
                item for item in latest_by_kind
                if item[1] >= 75 or str(item[2]).startswith('beacon:path_clear')
            ]
            if not latest_by_kind:
                return
        best = max(latest_by_kind, key=lambda x: (x[1], latest_by_kind.index(x)))
        text, prio, key = best
        msg = engine.make_message(text, prio, f'{key}:{time.monotonic_ns()}', scope='flight_guidance')
        self.deliver([msg])
