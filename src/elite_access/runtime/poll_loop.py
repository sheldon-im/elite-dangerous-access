"""ProductWorker main polling loop, command processing, and recovery maintenance."""
from __future__ import annotations

from contextlib import nullcontext
import re
import threading
import time
from pathlib import Path

from native.hubs.build_support import supported_features

from .. import runtime_common as common
from ..build_support_speech import build_support_notice, menu_block_notice
from ..enhanced_beacon import build_arrival_auto_target
from ..i18n import pick
from ..official_data import JournalTailer
from ..official_ingress import (
    append_official_sample,
    official_diagnostic_breaks_continuity,
    ordered_official_batch,
)
from ..product_provider import MenuObservation
from ..ui import UIProvider
from ..windows import HotkeyConflictError
from .constants import PRODUCT_RECOVERY, PRODUCT_STOPPED
from .lifecycle import validate_product_command


class PollLoopMixin:
    def _reset_session_runtime_state(
        self,
        *,
        awaiting_cockpit_location: bool,
        ship_destroyed: bool,
    ) -> None:
        """Clear cross-session docking, hyperspace, monitor, beacon, and queue state."""
        self._awaiting_cockpit_location = awaiting_cockpit_location
        self._ship_destroyed = ship_destroyed
        self._docking_computer_active = False
        self._star_blocks_forward_path = False
        self.ship_computer_monitor.reset()
        self.flight_monitor.reset()
        self.attitude_monitor.reset()
        self.planetary_monitor.reset()
        self.docking_monitor.reset()
        self.combat_survival_monitor.reset()
        if getattr(self, 'combat_tactical_monitor', None) is not None:
            self.combat_tactical_monitor.reset()
        self._last_crosshair_locked = False
        self._last_beacon_mode_decision = None
        sb = getattr(self, 'spatial_beacon', None)
        if sb is not None and hasattr(sb, 'set_combat_state'):
            sb.set_combat_state(pursuit=False, yield_to_crosshair=False)
        ca = getattr(self, 'combat_audio', None)
        if ca is not None:
            ca.update_crosshair(None)
            ca.update_hostiles(())
        self.obstacle_advisor.reset()
        self.star_avoidance.reset()
        td_gal = getattr(self, '_teardown_galaxy_map_state', None)
        if callable(td_gal):
            td_gal(close_snap=False)
        pja = getattr(self, 'post_jump_avoidance', None)
        if callable(getattr(pja, 'reset', None)):
            pja.reset()
        had_escape_stream = bool(self._escape_align_active or self._escape_probe_active)
        ca_align = getattr(self, 'compass_align', None)
        if callable(getattr(ca_align, 'set_escape_vector_mode', None)):
            ca_align.set_escape_vector_mode(False)
        self._escape_align_active = False
        self._escape_align_is_jump = False
        self._escape_probe_active = False
        self._whisper_gate.reset()
        self._docking_granted_active = False
        self._docking_pad_number = None
        self._docking_pad_live = False
        self._orbital_hud_live = False
        self._last_orbital_pitch_deg = None
        self._orbital_hold_level = False
        self._last_valid_near_planet_mono = 0.0
        self._last_orbital_body_name = None
        self._current_approach_body_id = None
        self._current_star_body_id = None
        self._current_star_body_name = None
        self._current_system_address = None
        self._star_neighborhood_active = False
        self._star_clear_since_mono = None
        self._set_arrival_auto_target(None)
        self._cached_status_dest = (False, None)
        self._supercruise_exit_grace_until_mono = 0.0
        self._last_generic_hud_message = None
        self._hyperspace_jump_in_progress = False
        self._hyperspace_tunnel_observed = False
        self._hyperspace_tunnel_ts_ns = 0
        self._pja_native_trigger_ts_ns = 0
        self._pending_fsd_jump_arrival = None
        self._deferred_post_jump_overview = None
        self._native_sc_ready_for_pja = False
        self._pending_jump_star_class = None
        self._current_system_star_class = None
        self._near_body_for_escape = False
        self._drain_queue(self._ship_computer_samples)
        self._drain_queue(self._orbital_samples)
        self._drain_queue(self._docking_samples)
        self._drain_queue(self._combat_survival_samples)
        self._drain_queue(self._collision_samples)
        self._drain_queue(self._radar_samples)
        for q_name in ('_post_jump_complete_queue', '_post_jump_abort_queue', '_escape_aligned_queue'):
            q = getattr(self, q_name, None)
            if q is not None:
                self._drain_queue(q)
        if self.horizon_beacon is not None:
            self.horizon_beacon.update_orbital(None)
        if self.docking_beacon is not None:
            self.docking_beacon.update_pad(None)
            self.docking_beacon.set_enabled(False)
        if self.proximity_beacon is not None:
            self.proximity_beacon.update_proximity(0, impact=False, suppressed=True)
        reset_ms = getattr(self, '_reset_mining_sonar_state', None)
        if callable(reset_ms):
            reset_ms()
        reset_mm = getattr(self, '_reset_mining_monitor_state', None)
        if callable(reset_mm):
            reset_mm()
        reset_enh = getattr(self, '_reset_enhanced_beacon_state', None)
        if callable(reset_enh):
            reset_enh(clear_seamless=True)
        if had_escape_stream and isinstance(self.provider, UIProvider):
            still_streaming = bool(
                (self.spatial_beacon is not None and self.spatial_beacon.enabled)
                or self._interdiction_auto_beacon_active
                or self._scoop_auto_beacon_active
                or getattr(self, '_seamless_beacon_auto_active', False)
            )
            if not still_streaming:
                self.provider.set_compass_streaming(False, callback=None)
        gate = getattr(self, 'dashboard_gate', None)
        if gate is not None and hasattr(gate, 'configure_boost_guard'):
            if getattr(gate, '_boost_guard_reason', None) in ('docking', 'docking_pad'):
                gate.configure_boost_guard(active=False, reason='')
        reset_rc = getattr(self, '_reset_review_cursor', None)
        if callable(reset_rc):
            reset_rc()
        if isinstance(self.provider, UIProvider):
            self.provider.reset_ship_computer_state()

    def _set_arrival_auto_target(self, value: dict | None) -> None:
        with getattr(self, '_enhanced_lock', None) or nullcontext():
            self._arrival_auto_target = value

    def _record_star_body_meta(self, payload: dict, *, clear_first: bool = False) -> None:
        if clear_first:
            self._current_star_body_id = None
            self._current_star_body_name = None
            self._current_system_address = None
            self._star_neighborhood_active = False
            self._star_clear_since_mono = None
        sys_addr = payload.get('SystemAddress')
        if type(sys_addr) is int and sys_addr > 0:
            prev_sys = getattr(self, '_current_system_address', None)
            if not clear_first and prev_sys not in (None, sys_addr):
                self._current_star_body_id = None
                self._current_star_body_name = None
                self._star_neighborhood_active = False
                self._star_clear_since_mono = None
            self._current_system_address = sys_addr
        btype = payload.get('BodyType')
        if btype == 'Star':
            self._star_neighborhood_active = True
            self._star_clear_since_mono = None
            bid = payload.get('BodyID')
            if type(bid) is int:
                self._current_star_body_id = bid
            bname = payload.get('Body')
            if isinstance(bname, str) and bname.strip():
                self._current_star_body_name = bname.strip()
        elif btype in ('Planet', 'Station', 'PlanetaryRing'):
            self._star_neighborhood_active = False
            self._star_clear_since_mono = None

    def _announce_access_limits(self, menu_reason) -> None:
        """Speak build support once per cycle, then any menu-reading block once per reason."""
        if self.engine is None:
            return
        build_id = self.install.get('build_id') if isinstance(self.install, dict) else None
        # Only the memory-reading provider depends on build tables.
        if isinstance(self.provider, UIProvider) and not getattr(self, '_build_support_announced', False):
            self._build_support_announced = True
            notice = build_support_notice(build_id)
            if notice:
                self.deliver([self.engine.make_message(notice, 90, 'system:build_support', scope='status')])
        if menu_reason in ('ui_build_unsupported', 'ui_access_denied'):
            if getattr(self, '_announced_ui_block_reason', None) != menu_reason:
                self._announced_ui_block_reason = menu_reason
                # The build notice already said menus are off; do not repeat it.
                if (menu_reason == 'ui_build_unsupported' and isinstance(self.provider, UIProvider)
                        and 'menus' not in supported_features(build_id)):
                    return
                self.deliver([self.engine.make_message(
                    menu_block_notice(menu_reason), 90, f'system:{menu_reason}', scope='status')])
        elif isinstance(menu_reason, str) and (menu_reason.startswith('ui_focus:') or menu_reason == 'no_active_ui'):
            self._announced_ui_block_reason = None

    def poll(self, *, throttle_official: bool = False, _owner_verified: bool = False):
        self._owner_thread_id = threading.get_ident()
        if self.stop.is_set() or not self.state['product_running']:
            return
        observer = self.input_observer
        if observer is not None:
            # The callback only changes the gate and signals. All NVDA cancel
            # requests stay on the existing queue path, outside the hook.
            if hasattr(observer.gate, 'keydown_changed') and observer.gate.keydown_changed.is_set():
                kd_seq_fn = getattr(observer.gate, 'keydown_press_seq', None)
                kd_seq = kd_seq_fn() if callable(kd_seq_fn) else None
                observer.gate.keydown_changed.clear()
                last_kd_seq = getattr(self, '_last_interrupted_keydown_seq', 0)
                should_interrupt_kd = (kd_seq is None) or (kd_seq > last_kd_seq)
                if should_interrupt_kd:
                    if kd_seq is not None:
                        self._last_interrupted_keydown_seq = kd_seq
                    dash_open = bool(
                        self.dashboard_gate is not None
                        and getattr(self.dashboard_gate, 'is_open', False)
                    )
                    ui_focus_active = False
                    if self._is_managed_ui_provider(self.provider):
                        live_focus_fn = getattr(self.provider, 'has_live_ui_focus_for_cancel', None)
                        if callable(live_focus_fn):
                            ui_focus_active = bool(live_focus_fn())
                        else:
                            ui_focus_active = bool(getattr(self.provider, 'has_active_ui_context', lambda: False)())
                    if (self.speech is not None
                            and hasattr(self.speech, 'interrupt_focus')
                            and (dash_open or ui_focus_active)):
                        self.speech.interrupt_focus(reason='navigation_keydown')
            if observer.gate.changed.is_set():
                observer.gate.changed.clear()
                self.refresh_speech()
            self.state['input_observer'] = observer.status()
        need_owner_check = (
            not _owner_verified
            or self._input_exit_transition() is not None
            or (observer is not None and bool(self.state['input_observer'].get('error')))
        )
        if need_owner_check:
            observed = self.retained_game()
            if observed['status'] == 'owner_exit_pending':
                self._publish_input_exit_pending()
                return
            if observed['status'] == 'exited':
                self.pause(reason='game_exited')
                return
            if observed['status'] != 'running':
                raise RuntimeError(pick(
                    '제품 관측 대상이 더 이상 실행 중이 아닙니다.',
                    'Product target process is no longer running.',
                ))
        # Only the original retained handle can establish exit. The earlier
        # exit branch does not clear a previously recorded observer failure.
        if observer is not None and self.state['input_observer'].get('error'):
            raise RuntimeError('product_input_observer_failed')
        if common.executable_signature(Path(self.install['executable'])) != self.signature:
            raise RuntimeError(pick(
                '제품 관측 중 게임 실행파일이 변경됐습니다.',
                'Game executable changed during product observation.',
            ))
        self.state['menus'] = self.provider.status()
        menu_reason = self.state['menus'].get('reason') if isinstance(self.state['menus'], dict) else None
        self._announce_access_limits(menu_reason)
        now_mono = time.monotonic()
        for source, reader in self.readers:
            if self.stop.is_set():
                break
            if throttle_official:
                if source == 'journal':
                    if (self._last_journal_poll > 0.0
                            and now_mono - self._last_journal_poll < self.JOURNAL_POLL_INTERVAL_S):
                        continue
                    self._last_journal_poll = now_mono
                elif source == 'status':
                    cur_native_seq = (
                        self.provider.native_status_read_seq()
                        if isinstance(self.provider, UIProvider)
                        else self._last_native_status_seq
                    )
                    native_advanced = cur_native_seq != self._last_native_status_seq
                    if (
                        not native_advanced
                        and self._last_status_poll > 0.0
                        and now_mono - self._last_status_poll < self.STATUS_POLL_INTERVAL_S
                    ):
                        continue
                    self._last_status_poll = now_mono
                    self._last_native_status_seq = cur_native_seq
            if self._is_managed_ui_provider(self.provider) and (
                isinstance(reader, JournalTailer)
                or getattr(reader, 'supports_idle_checkpoint', False)
            ):
                samples = reader.poll_samples(idle_checkpoint=self._deliver_waiting_menu)
            else:
                samples = reader.poll_samples()
            batch = ordered_official_batch(samples, reader.drain_diagnostics(), source=source,
                                            reader_run_id=reader.reader_run_id)
            official_messages = []
            for kind, item in batch:
                if self.stop.is_set():
                    break
                if kind == 'diagnostic':
                    self.record('system', 'reader_diagnostic', {'source': source, **item})
                    if official_diagnostic_breaks_continuity(source, item.get('code')):
                        self.engine.invalidate_official_source(source, item['code'])
                    continue
                event = append_official_sample(self.record, item, source=source,
                                               reader_run_id=reader.reader_run_id)
                if source == 'status' and isinstance(event, dict):
                    st_payload = event.get('payload') or {}
                    st_dest = st_payload.get('Destination')
                    if isinstance(st_dest, dict) and type(st_dest.get('Body')) is int:
                        self._status_dest_body_id = st_dest['Body']
                    else:
                        self._status_dest_body_id = None
                if source == 'journal' and isinstance(event, dict):
                    ev_kind = event.get('kind')
                    ev_payload = event.get('payload') or {}
                    eddn = getattr(self, 'eddn_contributor', None)
                    origin = getattr(item, 'origin', None)
                    if (
                        eddn is not None
                        and getattr(origin, 'identity_method', None) != 'native_ram_hub'
                        and getattr(origin, 'continuity_reason', None) != 'native_data_flow_hub'
                    ):
                        try:
                            eddn.on_journal_event(ev_payload)
                        except Exception:
                            pass
                    self._release_fsd_charge_gap_hold(ev_kind)
                    if ev_kind in ('LoadGame', 'Died', 'Resurrect'):
                        coalesce = getattr(self, '_coalesce_last_mono', None)
                        if isinstance(coalesce, dict):
                            coalesce.clear()
                    settle = getattr(self, 'alarm_settle', None)
                    if settle is not None:
                        settle.on_journal_event(ev_kind, time.monotonic())
                    fm_mode_fn = getattr(self.flight_monitor, 'on_flight_mode_event', None)
                    if callable(fm_mode_fn):
                        fm_mode_fn(ev_kind)
                    if ev_kind == 'SupercruiseDestinationDrop':
                        self._last_sc_destination_drop = True
                    elif ev_kind in ('LoadGame', 'Died', 'Resurrect', 'Docked', 'SupercruiseEntry', 'FSDJump'):
                        self._last_sc_destination_drop = False
                    if ev_kind in ('Loadout', 'LoadGame'):
                        if ev_kind == 'LoadGame':
                            self._reset_session_runtime_state(
                                awaiting_cockpit_location=True,
                                ship_destroyed=False,
                            )
                        ship_nm = ev_payload.get('Ship')
                        if isinstance(ship_nm, str) and ship_nm.strip():
                            self._current_ship_name = ship_nm.strip()
                            if self.post_jump_avoidance is not None:
                                self.post_jump_avoidance.set_ship_name(self._current_ship_name)
                    elif ev_kind in ('NavRoute', 'NavRouteClear'):
                        if ev_kind == 'NavRoute':
                            self._set_arrival_auto_target(None)
                        self._last_companion_poll = 0.0
                        self._poll_companions(time.monotonic())
                    elif ev_kind == 'FSDTarget':
                        with getattr(self, '_enhanced_lock', None) or nullcontext():
                            arr_st = getattr(self, '_arrival_auto_target', None)
                            if isinstance(arr_st, dict):
                                ft_sys = ev_payload.get('SystemAddress')
                                ft_name = ev_payload.get('Name')
                                arr_sys = arr_st.get('system_address')
                                arr_name = arr_st.get('system_name')
                                same_sys = (
                                    (type(ft_sys) is int and type(arr_sys) is int and ft_sys == arr_sys)
                                    or (
                                        isinstance(ft_name, str) and ft_name.strip()
                                        and isinstance(arr_name, str) and arr_name.strip()
                                        and ft_name.strip().casefold() == arr_name.strip().casefold()
                                    )
                                )
                                if not same_sys:
                                    self._arrival_auto_target = None
                    elif ev_kind == 'DockingGranted':
                        self._docking_granted_active = True
                        pad_val = ev_payload.get('LandingPad')
                        self._docking_pad_number = pad_val if type(pad_val) is int and pad_val > 0 else None
                    elif ev_kind in ('DockingCancelled', 'DockingTimeout'):
                        self._docking_granted_active = False
                        self._docking_pad_number = None
                        self._docking_pad_live = False
                        self.docking_monitor.reset()
                        self._drain_queue(self._docking_samples)
                        if self.docking_beacon is not None:
                            self.docking_beacon.update_pad(None)
                            self.docking_beacon.set_enabled(False)
                    elif ev_kind in ('Died', 'Resurrect'):
                        self._reset_session_runtime_state(
                            awaiting_cockpit_location=False,
                            ship_destroyed=(ev_kind == 'Died'),
                        )
                    elif ev_kind == 'Location':
                        self._awaiting_cockpit_location = False
                        self._ship_destroyed = False
                        self._star_blocks_forward_path = False
                        self._record_star_body_meta(ev_payload, clear_first=False)
                    elif ev_kind == 'Undocked':
                        self._awaiting_cockpit_location = False
                    elif ev_kind == 'Music':
                        track = str(ev_payload.get('MusicTrack') or '').strip()
                        self._docking_computer_active = (track == 'DockingComputer')
                    elif ev_kind in ('HeatWarning', 'HeatDamage'):
                        if self.post_jump_avoidance is not None:
                            self.post_jump_avoidance.on_heat_event()
                    elif ev_kind == 'HullDamage':
                        self._play_collider_impact(intensity=1.0)
                    elif ev_kind in ('RepairAll', 'Repair', 'RebootRepair'):
                        self.ship_computer_monitor.clear_runtime_faults()
                    elif ev_kind == 'StartJump':
                        self._hyperspace_tunnel_observed = False
                        self._hyperspace_tunnel_ts_ns = 0
                        if ev_payload.get('JumpType') == 'Hyperspace':
                            self._hyperspace_jump_in_progress = True
                            self._deferred_post_jump_overview = None
                            self._native_sc_ready_for_pja = False
                            self._current_system_star_class = None
                            self._current_star_body_id = None
                            self._current_star_body_name = None
                            self._current_system_address = None
                            self._star_neighborhood_active = False
                            self._star_clear_since_mono = None
                            self._set_arrival_auto_target(None)
                            self._cached_status_dest = (False, None)
                            self._supercruise_exit_grace_until_mono = 0.0
                            raw_sc = ev_payload.get('StarClass')
                            raw_dest = ev_payload.get('StarSystem')
                            dest_sys = raw_dest.strip() if isinstance(raw_dest, str) and raw_dest.strip() else None
                            self._pending_jump_star_class = (
                                (dest_sys, raw_sc.strip())
                                if isinstance(raw_sc, str) and raw_sc.strip()
                                else None
                            )
                            if self.post_jump_avoidance is not None:
                                self.post_jump_avoidance.on_hyperspace_start(
                                    star_class=raw_sc,
                                )
                            reset_enh = getattr(self, '_reset_enhanced_beacon_state', None)
                            if callable(reset_enh):
                                reset_enh(clear_seamless=False, keep_jump_arrival=False)
                        else:
                            self._hyperspace_jump_in_progress = False
                            self._pending_jump_star_class = None
                    elif ev_kind == 'SupercruiseExit':
                        self._hyperspace_jump_in_progress = False
                        self._deferred_post_jump_overview = None
                        self._native_sc_ready_for_pja = False
                        self._pending_jump_star_class = None
                        self._last_generic_hud_message = None
                        self._record_star_body_meta(ev_payload, clear_first=False)
                        self._supercruise_exit_grace_until_mono = time.monotonic() + 2.5
                        if self.post_jump_avoidance is not None:
                            self.post_jump_avoidance.on_supercruise_exit()
                        locked_drop = bool(getattr(self, '_last_sc_destination_drop', False))
                        self._last_sc_destination_drop = False
                        btype = ev_payload.get('BodyType')
                        emergency_star_drop = bool(btype == 'Star' and not locked_drop)
                        if btype == 'Station' and locked_drop:
                            self.flight_monitor.on_station_drop(
                                ev_payload.get('Body') or ev_payload.get('StationName')
                            )
                        elif btype in ('Star', 'Planet', 'PlanetaryRing'):
                            self._near_body_for_escape = True
                            glide_active = self._read_valid_state('flight.glide_mode') is True
                            recent_imp = bool(self.ship_computer_monitor.recent_impact())
                            if not locked_drop and not glide_active and (btype == 'Star' or recent_imp):
                                self._play_collider_impact(intensity=1.0)
                        reset_enh = getattr(self, '_reset_enhanced_beacon_state', None)
                        if callable(reset_enh):
                            reset_enh(clear_seamless=emergency_star_drop, keep_jump_arrival=False)
                    elif ev_kind == 'ProspectedAsteroid':
                        note_jdep = getattr(self, '_note_journal_prospected_depleted', None)
                        if callable(note_jdep):
                            note_jdep(ev_payload)
                    elif ev_kind == 'SAAScanComplete':
                        on_dss_complete = getattr(self, '_on_dss_journal_complete', None)
                        if callable(on_dss_complete):
                            on_dss_complete(ev_payload)
                    elif ev_kind == 'Interdicted':
                        self._deferred_post_jump_overview = None
                        self._native_sc_ready_for_pja = False
                    elif ev_kind == 'ApproachBody':
                        self._near_body_for_escape = True
                        self._star_neighborhood_active = False
                        self._star_clear_since_mono = None
                        bid = ev_payload.get('BodyID')
                        self._current_approach_body_id = bid if type(bid) is int else None
                    elif ev_kind in ('SupercruiseEntry', 'FSDJump', 'Docked', 'LeaveBody'):
                        self._near_body_for_escape = False
                        if ev_kind in ('SupercruiseEntry', 'FSDJump', 'Docked'):
                            self._awaiting_cockpit_location = False
                            self._hyperspace_jump_in_progress = False
                            if ev_kind in ('SupercruiseEntry', 'FSDJump'):
                                self._supercruise_exit_grace_until_mono = 0.0
                            if ev_kind in ('SupercruiseEntry', 'Docked'):
                                self._pending_jump_star_class = None
                            self._docking_computer_active = False
                            self._star_blocks_forward_path = False
                            if ev_kind in ('FSDJump', 'Docked'):
                                self._deferred_post_jump_overview = None
                                self._native_sc_ready_for_pja = False
                            if ev_kind == 'Docked':
                                self._ship_destroyed = False
                                self._star_neighborhood_active = False
                                self._star_clear_since_mono = None
                                self._set_arrival_auto_target(None)
                                self._cached_status_dest = (False, None)
                            self._last_generic_hud_message = None
                            self.flight_monitor.reset()
                            self._docking_granted_active = False
                            self._docking_pad_number = None
                            self._docking_pad_live = False
                            self.docking_monitor.reset()
                            self.combat_survival_monitor.reset()
                            if getattr(self, 'combat_tactical_monitor', None) is not None:
                                self.combat_tactical_monitor.reset()
                            self._last_crosshair_locked = False
                            self._last_beacon_mode_decision = None
                            sb_nav = getattr(self, 'spatial_beacon', None)
                            if sb_nav is not None and hasattr(sb_nav, 'set_combat_state'):
                                sb_nav.set_combat_state(pursuit=False, yield_to_crosshair=False)
                            if getattr(self, 'combat_audio', None) is not None:
                                self.combat_audio.update_crosshair(None)
                                self.combat_audio.update_hostiles(())
                            self._whisper_gate.reset()
                            self._drain_queue(self._docking_samples)
                            self._drain_queue(self._combat_survival_samples)
                            if self.docking_beacon is not None:
                                self.docking_beacon.update_pad(None)
                                self.docking_beacon.set_enabled(False)
                            self._reset_enhanced_beacon_state(
                                clear_seamless=(ev_kind == 'Docked'),
                                keep_jump_arrival=(ev_kind == 'FSDJump'),
                            )
                            if self.proximity_beacon is not None:
                                self.proximity_beacon.update_proximity(0, impact=False, suppressed=True)
                            reset_ms = getattr(self, '_reset_mining_sonar_state', None)
                            if callable(reset_ms):
                                reset_ms()
                            reset_mm = getattr(self, '_reset_mining_monitor_state', None)
                            if callable(reset_mm):
                                reset_mm()
                            if ev_kind == 'Docked':
                                self.ship_computer_monitor.clear_runtime_faults()
                        if ev_kind in ('FSDJump', 'Docked', 'LeaveBody'):
                            self._star_neighborhood_active = False
                            self._star_clear_since_mono = None
                            self.attitude_monitor.reset()
                            self.planetary_monitor.reset()
                            self._orbital_hud_live = False
                            self._last_orbital_pitch_deg = None
                            self._orbital_hold_level = False
                            self._last_valid_near_planet_mono = 0.0
                            self._last_orbital_body_name = None
                            self._current_approach_body_id = None
                            self._drain_queue(self._orbital_samples)
                            if self.horizon_beacon is not None:
                                self.horizon_beacon.update_orbital(None)
                        if ev_kind == 'FSDJump':
                            self._record_star_body_meta(ev_payload, clear_first=True)
                            arr_mono = time.monotonic()
                            self._last_fsd_jump_arrival_mono = arr_mono
                            self._cached_status_dest = (False, None)
                            self._set_arrival_auto_target(build_arrival_auto_target(ev_payload, now_mono=arr_mono))
                            raw_arr_sys = ev_payload.get('StarSystem')
                            arr_sys = raw_arr_sys.strip() if isinstance(raw_arr_sys, str) and raw_arr_sys.strip() else None
                            raw_arr_cls = ev_payload.get('StarClass')
                            arr_cls = raw_arr_cls.strip() if isinstance(raw_arr_cls, str) and raw_arr_cls.strip() else None
                            pending_sc = getattr(self, '_pending_jump_star_class', None)
                            if not arr_cls and isinstance(pending_sc, tuple) and len(pending_sc) == 2:
                                p_sys, p_cls = pending_sc
                                if (p_sys and arr_sys and p_sys.casefold() == arr_sys.casefold()) or (not p_sys and not arr_sys):
                                    arr_cls = p_cls
                            self._current_system_star_class = (arr_sys, arr_cls) if arr_cls else None
                            self._pending_jump_star_class = None
                            self._pending_fsd_jump_arrival = (
                                ev_payload.get('StarClass'),
                                self._current_ship_name,
                            )
                            self._pja_last_journal_fsd_jump_mono = arr_mono
                            if self.post_jump_avoidance is not None:
                                self.post_jump_avoidance.on_journal_fsd_jump(star_class=arr_cls, ts_mono=arr_mono)
                consumed_msgs = self.controller.consume_official(event, item)
                if source == 'journal' and isinstance(event, dict) and event.get('kind') == 'FSDJump':
                    defer_fn = getattr(self, '_maybe_defer_post_jump_overview', None)
                    if callable(defer_fn):
                        consumed_msgs = defer_fn(consumed_msgs)
                if getattr(self.engine, 'last_rejection', None) is None and isinstance(event, dict):
                    if source == 'status':
                        official_messages.extend(self._observe_status_fuel(event.get('payload') or {}))
                    elif source == 'journal':
                        ev_kind_ok = event.get('kind')
                        ev_payload_ok = event.get('payload') or {}
                        if (ev_kind_ok in (
                                'LoadGame', 'Docked', 'Died', 'Resurrect',
                                'RefuelAll', 'RefuelPartial', 'FSDJump',
                            )
                                or (ev_kind_ok == 'StartJump' and ev_payload_ok.get('JumpType') == 'Hyperspace')):
                            fuel_burn = getattr(self, '_fuel_burn', None)
                            if fuel_burn is not None:
                                fuel_burn.reset()
                            self._prev_fuel_main = None
                if (
                    source == 'status'
                    and isinstance(self.provider, UIProvider)
                    and self.provider.is_alive_healthy()
                ):
                    st_payload = event.get('payload') if isinstance(event, dict) else getattr(event, 'payload', None)
                    ev_gui = st_payload.get('GuiFocus') if isinstance(st_payload, dict) else None
                    if type(ev_gui) is int and ev_gui in (1, 2, 3, 4, 5):
                        consumed_msgs = [m for m in consumed_msgs if m.key != 'status:gui_focus']
                official_messages.extend(consumed_msgs)
            if official_messages:
                self.deliver(official_messages)
        if self.stop.is_set():
            self._drain_current_menu_records()
            return
        self._poll_companions(now_mono)
        self._drain_pending_settings()
        self._sync_dashboard_context()
        self._poll_dashboard()
        self._poll_collision_monitor()
        self._poll_radar_monitor()
        poll_mm = getattr(self, '_poll_mining_monitor', None)
        if callable(poll_mm):
            poll_mm()
        poll_ms = getattr(self, '_poll_mining_sonar', None)
        if callable(poll_ms):
            poll_ms()
        poll_gal = getattr(self, '_poll_galaxy_map_monitor', None)
        if callable(poll_gal):
            poll_gal()
        poll_snap = getattr(self, '_poll_galaxy_map_snap_results', None)
        if callable(poll_snap):
            poll_snap()
        poll_mf = getattr(self, '_poll_map_focus_results', None)
        if callable(poll_mf):
            poll_mf()
        self._poll_ship_computer_monitor()
        self._poll_flight_monitor()
        self._poll_attitude_monitor()
        self._poll_docking_monitor()
        self._poll_fss_speech()
        poll_dss_speech = getattr(self, '_poll_dss_speech', None)
        if callable(poll_dss_speech):
            poll_dss_speech()
        self._poll_combat_survival_monitor()
        self._poll_combat_tactical_monitor()
        self._poll_escape_aligned()
        self._poll_post_jump_complete()
        self._poll_compass_angle_whisper()
        if self.stop.is_set():
            self._drain_current_menu_records()
            return
        menu_messages = []
        for observation in self.provider.poll():
            if not isinstance(observation, MenuObservation) or observation.context != self.context:
                raise RuntimeError(pick(
                    '현재 제품 관측 세대·프로세스와 메뉴 공급자의 자료가 다릅니다.',
                    'Menu provider data does not match the current product generation or process.',
                ))
            observed = self.retained_game()
            if observed['status'] == 'owner_exit_pending':
                self._publish_input_exit_pending()
                return
            if observed['status'] == 'exited':
                self.pause(reason='game_exited')
                return
            if observed['status'] != 'running':
                raise RuntimeError(pick(
                    '메뉴 수신 중 제품 관측 대상의 생존 상태를 확인하지 못했습니다.',
                    'Could not confirm target process liveness while receiving menu data.',
                ))
            if self.stop.is_set():
                break
            event = self.record('native', observation.kind, observation.payload, observed_at=observation.received_at)
            menu_messages.extend(self.controller.consume(event))
        if self._is_managed_ui_provider(self.provider):
            menu_messages.extend(self.provider.poll_messages())
        # Consume the whole menu batch before transport. Each later focus or
        # lifetime invalidates earlier leases, including a final unknown/exit.
        self.deliver(menu_messages)
        self._drain_current_menu_records()
        self.refresh_speech()
        # A repeat command describes the observations just received, never a
        # pre-poll state while newer focus events are already waiting.
        while not self.stop.is_set() and not self.hotkey_commands.empty():
            self.deliver(self.command_messages(self.hotkey_commands.get()))

    def process_commands(self):
        directory = self.session / 'commands'
        directory.mkdir(exist_ok=True)
        pending = (file for file in sorted(directory.glob('*.json')) if file.name not in self.handled)
        for index, file in enumerate(pending):
            if index >= 256:
                break
            self.handled.add(file.name)
            receipt = {'id': file.stem, 'processed_at': common.now(), 'success': False}
            command = {}
            resume_started = False
            try:
                if not re.fullmatch('[0-9a-f]{32}', file.stem) or file.stat().st_size > 65536:
                    raise ValueError(pick(
                        '제품 명령 파일이 유효하지 않습니다.',
                        'Invalid product command file.',
                    ))
                command = common.read_json(file)
                if command.get('id') != file.stem:
                    raise ValueError(pick(
                        '제품 명령 식별자가 파일과 다릅니다.',
                        'Product command ID does not match the filename.',
                    ))
                validate_product_command(command, self.state)
                if command['kind'] != 'stop' and self._input_exit_transition() is not None:
                    raise RuntimeError('product_input_owner_exit_unconfirmed')
                if command['kind'] == 'stop':
                    if self.state['phase'] != PRODUCT_STOPPED:
                        complete = self.pause()
                        pending = self.state.get('cleanup_pending') is True
                        receipt.update(success=complete or pending, stop_requested=True,
                                       cleanup_complete=complete, cleanup_pending=pending)
                    else:
                        receipt.update(success=True, stop_requested=True,
                                       cleanup_complete=True, cleanup_pending=False)
                elif command['kind'] == 'resume':
                    if self._exit_on_stop and self.stop.is_set():
                        raise RuntimeError(pick(
                            '종료 중인 제품 실행기는 재개할 수 없습니다.',
                            'Cannot resume a product runner that is exiting on stop.',
                        ))
                    resume_started = True
                    receipt['success'] = self.start_cycle()
                else:
                    if self.stop.is_set():
                        raise RuntimeError(pick(
                            '중지 요청 뒤에는 제품 안내를 전달하지 않습니다.',
                            'Will not deliver product announcements after stop was requested.',
                        ))
                    self.deliver(self.command_messages(command['command']))
                    receipt['success'] = True
            except Exception as error:
                receipt['error'] = str(error)
                self.record('system', 'product_command_rejected', receipt)
                # A partially started provider is also a cleanup obligation.
                if resume_started:
                    self.state['last_error'] = str(error)
                    if isinstance(error, HotkeyConflictError):
                        self.state['startup_notice'] = str(error)
                    self.pause(reason='resume_failed')
            common.atomic_json(self.session / 'receipts' / file.name, receipt, replace_existing=False)

    RECOVERY_MAX_ATTEMPTS = 5
    RECOVERY_PENDING_MAX_ATTEMPTS = 20

    def maintain_recovery(self, *, max_attempts: int | None = None):
        # Disk/trace failures cannot release the original process capability
        # while a provider or hotkey worker still needs cleanup.
        attempts = 0
        non_pending_attempts = 0
        while (not self.cleanup_proof.complete or self.hotkeys is not None or self.speech is not None
                or self.input_observer is not None) and (
                self.owned_handle is not None or self.provider is not None
                or self.hotkeys is not None or self.speech is not None or self.input_observer is not None):
            attempts += 1
            try:
                self.publish(PRODUCT_RECOVERY, required=False)
                self.process_commands()
                self.pause(reason='recovery_retry', speech_timeout=.05)
            except Exception as error:
                self.state['recovery_control_error'] = type(error).__name__
            if (self.cleanup_proof.complete and self.hotkeys is None
                    and self.speech is None and self.input_observer is None):
                break
            if self.state.get('cleanup_pending') is not True:
                non_pending_attempts += 1
            if max_attempts is not None:
                exhausted = attempts >= max_attempts
            else:
                exhausted = (
                    attempts >= self.RECOVERY_PENDING_MAX_ATTEMPTS
                    or non_pending_attempts >= self.RECOVERY_MAX_ATTEMPTS
                )
            if exhausted:
                self.state['recovery_exhausted'] = True
                self.state['recovery_attempts'] = attempts
                self.publish(PRODUCT_RECOVERY, required=False)
                break
            time.sleep(.1)
