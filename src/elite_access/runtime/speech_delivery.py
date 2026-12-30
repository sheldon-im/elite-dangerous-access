"""Speech lease validation, heat-alert coalescing, fuel runtime, delivery, and pause teardown."""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime
import threading
import time

from .. import runtime_common as common
from ..fuel_estimate import format_fuel_runtime
from ..i18n import pick
from ..product_provider import ProviderStopProof
from ..ui import UIProvider
from .constants import PRODUCT_RECOVERY, PRODUCT_STOPPED


class SpeechDeliveryMixin:
    """Mixin managing speech freshness, alert coalescing, delivery, and pause cleanup."""

    def message_is_current(self, message):
        # Every dispatch rechecks the live owner and lease. Worker threads use
        # the main-thread-updated liveness cache so they never call
        # retained_game() or mutate self.state across threads.
        controller = self.controller
        if (self.stop.is_set() or not self.state['product_running'] or controller is None
                or self._input_exit_transition() is not None):
            return False
        owner_tid = getattr(self, '_owner_thread_id', None)
        on_owner_thread = (owner_tid is None or threading.get_ident() == owner_tid)
        if on_owner_thread:
            if self.retained_game()['status'] != 'running' or controller is not self.controller:
                return False
        else:
            if not self._is_owner_live_for_worker() or controller is not self.controller:
                return False
        if message.lease is not None and message.lease.scope == 'current_menu':
            provider, context = self.provider, self.context
            if not self._is_managed_ui_provider(provider):
                return False
            observer = self.input_observer
            if (observer is None or observer.context is not context
                    or observer.owned_handle is not self.owned_handle):
                return False
            allow_held_ui = bool(getattr(provider, 'has_active_ui_context', lambda: False)())
            if allow_held_ui:
                try:
                    obs_ready = observer.output_ready(allow_held=True)
                except TypeError:
                    obs_ready = observer.output_ready()
            else:
                obs_ready = observer.output_ready()
            if not obs_ready:
                return False
            if on_owner_thread:
                self.acquisition_host_check(context, self.owned_handle)
            return (provider is self.provider and context is self.context
                    and observer is self.input_observer
                    and provider.message_is_current(message))
        return controller.message_is_current(message)

    def message_started(self, message):
        provider = self.provider
        if (message.lease is not None and message.lease.scope == 'current_menu'
                and self._is_managed_ui_provider(provider)):
            provider.message_started(message)

    def message_finished(self, message, result, cleanup_verified):
        provider = self.provider
        if (message.lease is not None and message.lease.scope == 'current_menu'
                and self._is_managed_ui_provider(provider)):
            provider.message_finished(message, result, cleanup_verified)

    def message_interrupted(self, message):
        provider = self.provider
        if (message.lease is not None and message.lease.scope == 'current_menu'
                and self._is_managed_ui_provider(provider)):
            fn = getattr(provider, 'message_interrupted', None)
            if callable(fn):
                fn(message)

    def command_messages(self, command):
        messages = self.controller.handle_command(command)
        provider = getattr(self, 'provider', None)
        if command == 'verbosity' and callable(getattr(provider, 'set_verbosity', None)):
            provider.set_verbosity(self.controller.verbosity)
        if command == 'repeat' and self._is_managed_ui_provider(self.provider):
            current = self.provider.repeat_messages()
            if current:
                # Official game-state reread remains in the same command.
                messages = [m for m in messages if m.key not in {
                    'repeat:menu', 'repeat:menu_unknown', 'repeat:menu_expired'}]
                messages.extend(current)
        return messages

    def refresh_speech(self):
        if self.speech is None:
            return
        self.state['speech_output'] = self.speech.refresh()
        for result in self.speech.drain_results():
            self.record('system', result['kind'], result)
            if (result['kind'] == 'speech_finished' and
                    (result.get('cleanup_verified') is not True or
                     result.get('result', {}).get('outcome') == 'not_submitted')):
                self.state['nvda'] = 'delivery_failed'
        if self.state['speech_output'].get('recovery_required'):
            raise RuntimeError(pick(
                '제품 음성 작업의 완료를 확인하지 못했습니다.',
                'Could not verify completion of product speech work.',
            ))

    # Heat-family speech (Journal HeatWarning, Status Overheating, ship computer "Heat levels
    # critical", overheated Supercruise entry) describes one condition; speak it once per window.
    HEAT_ALERT_COALESCE_S = 6.0
    SCA_ALERT_COALESCE_S = 2.5
    FUEL_SCOOP_FULL_COALESCE_S = 8.0
    _COALESCE_OPPOSITES: dict[str, str] = {
        'sca_on': 'sca_off',
        'sca_off': 'sca_on',
    }

    @staticmethod
    def _heat_alert_family_parts(key: str, text: str) -> str | None:
        if key.startswith(('ship:heat_damage', 'ship:hull_damage')):
            return None  # Escalations are never coalesced away.
        if key.startswith(('ship:heat_warning', 'status:overheating', 'ship:star_escape_supercruise:hot')):
            return 'heat'
        if key.startswith('sc:') and 'heat levels critical' in text.lower():
            return 'heat'
        if key.startswith('status:danger'):
            return 'danger'
        if key.startswith(('ship:fuel_main_empty', 'sc:fuel_drained')):
            return 'fuel_main'
        if key == 'sc:sc_assist' or key.startswith('sc:sc_assist:'):
            return 'sca_on'
        if key == 'sc:sc_assist_off' or key.startswith('sc:sc_assist_off:'):
            return 'sca_off'
        if key == 'ship:sca':
            low = text.lower()
            if '해제' in low or 'disengaged' in low or 'off' in low:
                return 'sca_off'
            if '활성화' in low or 'active' in low or 'engaged' in low or 'on' in low:
                return 'sca_on'
        if key == 'ship:fuel_scoop_full' or key.startswith('flight:fuel_scoop_100'):
            return 'fuel_scoop_full'
        return None

    @staticmethod
    def _heat_alert_family(message) -> str | None:
        key = str(getattr(message, 'key', '') or '')
        text = str(getattr(message, 'text', '') or '')
        if key.startswith('sc:') and '. ' in text:
            # Combined multi-alert ship-computer batch: never drop unrelated critical
            # alerts (e.g. canopy breach, incoming missile) alongside heat or fuel alerts.
            clauses = [c.strip() for c in text.split('. ') if c.strip()]
            if len(clauses) > 1:
                if all('heat levels critical' in c.lower() for c in clauses):
                    return 'heat'
                if key.startswith('sc:fuel_drained') and all(
                    'main fuel tank drained' in c.lower() for c in clauses
                ):
                    return 'fuel_main'
                return None
        return SpeechDeliveryMixin._heat_alert_family_parts(key, text)

    def _coalesce_heat_alerts(self, pending: list) -> tuple[list, list]:
        """Drop redundant speech for one heat (or main-tank-empty) episode.

        Returns ``(kept, dropped_keys)``. Generic ``status:danger`` is dropped while a heat
        alert covers the same moment.
        """
        now_m = time.monotonic()
        last_at = getattr(self, '_coalesce_last_mono', None)
        if isinstance(last_at, dict):
            for msg in pending:
                if str(getattr(msg, 'key', '') or '') == 'ship:fuel_scoop':
                    txt = str(getattr(msg, 'text', '') or '')
                    if '시작' in txt or 'started' in txt.lower():
                        last_at.pop('fuel_scoop_full', None)
        families = [self._heat_alert_family(m) for m in pending]
        if not any(families):
            return pending, []
        if not isinstance(last_at, dict):
            last_at = {}
            self._coalesce_last_mono = last_at
        chosen: dict[str, object] = {}
        for family in ('heat', 'fuel_main', 'sca_on', 'sca_off', 'fuel_scoop_full'):
            if family in ('sca_on', 'sca_off'):
                window = self.SCA_ALERT_COALESCE_S
            elif family == 'fuel_scoop_full':
                window = self.FUEL_SCOOP_FULL_COALESCE_S
            else:
                window = self.HEAT_ALERT_COALESCE_S
            prev = last_at.get(family)
            if prev is not None and (now_m - prev) < window:
                continue  # Same episode already spoken: drop every member in this batch.
            members = [m for m, f in zip(pending, families) if f == family]
            if not members:
                continue
            # Prefer the context-rich item (overheated Supercruise entry / main-tank-empty with
            # remaining time / localized Status SCA toggle / Journal fuel full); else highest priority.
            preferred = [m for m in members
                         if str(m.key).startswith(('ship:star_escape_supercruise:hot', 'ship:fuel_main_empty', 'ship:sca', 'ship:fuel_scoop_full'))]
            chosen[family] = (preferred or members)[0]
            last_at[family] = now_m
            opp = self._COALESCE_OPPOSITES.get(family)
            if opp:
                last_at.pop(opp, None)
        heat_recent = last_at.get('heat') is not None and (now_m - last_at['heat']) < self.HEAT_ALERT_COALESCE_S
        kept, dropped = [], []
        for message, family in zip(pending, families):
            if family is None:
                kept.append(message)
            elif family == 'danger':
                if heat_recent:
                    dropped.append(message.key)
                else:
                    kept.append(message)
            elif chosen.get(family) is message:
                kept.append(message)
            else:
                dropped.append(message.key)
        return kept, dropped

    TOGGLE_ECHO_COALESCE_S = 1.8
    _TOGGLE_ECHO_OPPOSITES: dict[str, str] = {
        'hud_mode_combat': 'hud_mode_analysis',
        'hud_mode_analysis': 'hud_mode_combat',
        'hardpoints_deploy': 'hardpoints_retract',
        'hardpoints_retract': 'hardpoints_deploy',
    }

    @staticmethod
    def _toggle_echo_family(message) -> str | None:
        key = str(getattr(message, 'key', '') or '')
        low = str(getattr(message, 'text', '') or '').strip().lower()
        if not low:
            return None
        if key == 'ship:hud_mode':
            if '전투' in low or 'combat' in low:
                return 'hud_mode_combat'
            if '분석' in low or 'analysis' in low:
                return 'hud_mode_analysis'
            return None
        if key.startswith('sc:right'):
            if low == 'combat mode activated':
                return 'hud_mode_combat'
            if low == 'analysis mode activated':
                return 'hud_mode_analysis'
            return None
        if key == 'ship:hardpoints':
            if '전개' in low or 'deploy' in low:
                return 'hardpoints_deploy'
            if '수납' in low or 'retract' in low or 'stow' in low:
                return 'hardpoints_retract'
            return None
        if key.startswith(('sc:log', 'sc:hardpoints_block')):
            if low == 'hardpoints deploying':
                return 'hardpoints_deploy'
            if low == 'hardpoints retracting':
                return 'hardpoints_retract'
            return None
        return None

    def _coalesce_toggle_echoes(self, pending: list) -> tuple[list, list]:
        """Deduplicate localized Status toggles vs English Ship Computer echoes without blocking reversals."""
        now_m = time.monotonic()
        families = [self._toggle_echo_family(m) for m in pending]
        if not any(families):
            return pending, []
        last_at = getattr(self, '_coalesce_last_mono', None)
        if not isinstance(last_at, dict):
            last_at = {}
            self._coalesce_last_mono = last_at
        chosen: dict[str, object] = {}
        for fam in ('hud_mode_combat', 'hud_mode_analysis', 'hardpoints_deploy', 'hardpoints_retract'):
            members = [m for m, f in zip(pending, families) if f == fam]
            if not members:
                continue
            prev = last_at.get(fam)
            if prev is not None and (now_m - prev) < self.TOGGLE_ECHO_COALESCE_S:
                continue
            preferred = [m for m in members if str(m.key).startswith(('ship:hud_mode', 'ship:hardpoints'))]
            chosen[fam] = (preferred or members)[0]
            last_at[fam] = now_m
            opp = self._TOGGLE_ECHO_OPPOSITES.get(fam)
            if opp:
                last_at.pop(opp, None)
        kept, dropped = [], []
        for message, fam in zip(pending, families):
            if fam is None or chosen.get(fam) is message:
                kept.append(message)
            else:
                dropped.append(message.key)
        return kept, dropped

    _FUEL_RUNTIME_KEYS = ('status:low_fuel', 'sc:fuel_reserves', 'sc:fuel_drained')

    def _with_fuel_runtime(self, pending: list) -> list:
        """Append the verified remaining-fuel-time estimate to low-fuel alerts when reliable."""
        estimator = getattr(self, '_fuel_burn', None)
        if estimator is None:
            return pending
        suffix = format_fuel_runtime(estimator.minutes_remaining())
        if not suffix:
            return pending
        out = []
        for message in pending:
            if str(message.key).startswith(self._FUEL_RUNTIME_KEYS) and suffix not in message.text:
                message = replace(message, text=message.text + suffix)
            out.append(message)
        return out

    def _observe_status_fuel(self, payload: dict) -> list:
        """Feed verified Status.json Fuel into the burn estimator; announce main-tank exhaustion once."""
        estimator = getattr(self, '_fuel_burn', None)
        if estimator is None or not isinstance(payload, dict) or self.engine is None:
            return []
        flags = payload.get('Flags')
        flags2 = payload.get('Flags2')
        if type(flags) is not int or (flags2 is not None and type(flags2) is not int):
            return []
        in_main_ship = bool(flags & (1 << 24))
        in_other_vehicle = bool(flags & ((1 << 25) | (1 << 26))) or bool(flags2 is not None and (flags2 & 1))
        docked_or_landed = bool(flags & ((1 << 0) | (1 << 1)))
        in_hyperspace = bool(flags & (1 << 30))
        if not in_main_ship or in_other_vehicle or docked_or_landed or in_hyperspace:
            estimator.reset()
            self._prev_fuel_main = None
            return []
        fuel = payload.get('Fuel')
        if not isinstance(fuel, dict):
            return []
        main, reservoir = fuel.get('FuelMain'), fuel.get('FuelReservoir')
        stamp = None
        raw_ts = payload.get('timestamp')
        if isinstance(raw_ts, str):
            try:
                stamp = datetime.fromisoformat(raw_ts.replace('Z', '+00:00'))
            except ValueError:
                stamp = None
        estimator.observe(stamp, main, reservoir, docked=False)
        prev_main = getattr(self, '_prev_fuel_main', None)
        numeric_main = main if isinstance(main, (int, float)) and not isinstance(main, bool) else None
        self._prev_fuel_main = numeric_main
        if (numeric_main is not None and numeric_main <= 0.0
                and isinstance(prev_main, (int, float)) and prev_main > 0.0):
            text = pick('주 연료 탱크 비었음, 보조 탱크만 남음', 'Main fuel tank empty, reservoir only')
            text += format_fuel_runtime(estimator.minutes_remaining())
            return [self.engine.make_message(text, 90, 'ship:fuel_main_empty', scope='status')]
        return []

    def deliver(self, messages):
        pending = []
        discarded = []
        for message in sorted(messages, key=lambda value: value.priority, reverse=True):
            if not self.message_is_current(message):
                discarded.append(message.key)
                continue
            pending.append(message)
        pending, coalesced = self._coalesce_heat_alerts(pending)
        pending, echo_coalesced = self._coalesce_toggle_echoes(pending)
        pending = self._with_fuel_runtime(pending)
        of_align = getattr(self, 'onfoot_align', None)
        if pending or getattr(self, '_deferred_onfoot_speech', None):
            from ..onfoot_steering import filter_deferred_fillet_speech
            pending = filter_deferred_fillet_speech(self, pending, of_align)
        prepared_at = common.now() if pending else None
        # Pause non-emergency auto-align pulses before handing speech to NVDA so
        # synthetic SendInput keystrokes never trigger NVDA's keyboard hook mid-utterance.
        if pending and (self.compass_align is not None or of_align is not None):
            total_chars = sum(len(getattr(m, 'text', '') or '') for m in pending)
            if total_chars > 0:
                if self.compass_align is not None:
                    self.compass_align.pause_for_speech(total_chars)
                if of_align is not None:
                    of_align.pause_for_speech(total_chars)
        # Enqueue speech before writing trace records so NVDA never waits on
        # JSONL/SQLite I/O. One enqueue publishes the whole valid batch.
        prov = getattr(self, 'provider', None)
        if pending and prov is not None and self._is_managed_ui_provider(prov):
            seq_fn = getattr(prov, 'message_press_seq', None)
            if callable(seq_fn):
                cur_wm = getattr(self, '_last_interrupted_keydown_seq', 0)
                for message in pending:
                    if message.lease is not None and message.lease.scope == 'current_menu':
                        m_seq = seq_fn(message)
                        if isinstance(m_seq, int) and m_seq > cur_wm:
                            cur_wm = m_seq
                self._last_interrupted_keydown_seq = cur_wm
        if self.speech is not None:
            self.state['speech_enqueue'] = self.speech.enqueue(pending)
        for key in discarded:
            self.record('system', 'speech_discarded', {'key': key, 'reason': 'stopped_or_expired'})
        for key in coalesced:
            k_str = str(key)
            if k_str.startswith(('ship:fuel_main_empty', 'sc:fuel_drained')):
                reason = 'fuel_alert_coalesced'
            elif k_str.startswith(('ship:fuel_scoop_full', 'flight:fuel_scoop_100')):
                reason = 'fuel_scoop_coalesced'
            else:
                reason = 'heat_alert_coalesced'
            self.record('system', 'speech_discarded', {'key': key, 'reason': reason})
        for key in echo_coalesced:
            self.record('system', 'speech_discarded', {'key': key, 'reason': 'toggle_echo_coalesced'})
        for message in pending:
            self.record('system', 'speech_prepared', asdict(message), observed_at=prepared_at)
            if self.transport is not None:
                self.state['speech_requests'] += 1
                backend_name = getattr(self.transport, 'name', None)
                self.record('system', 'speech_queued', {
                    'key': message.key,
                    'backend': backend_name if isinstance(backend_name, str) else 'prism',
                    'user_heard': None,
                })

    def pause(self, *, reason='requested', speech_timeout=2.0) -> bool:
        self.stop.set()
        observer_complete = True
        observer_pending = False
        if self.input_observer is not None:
            # Revoke before speech/provider cleanup. Incomplete unhook keeps
            # the exact observer, callback thread and original game owner.
            self.input_observer.gate.stop()
            try:
                observer_proof = self.input_observer.stop()
                observer_complete = observer_proof.complete is True
                self.state['input_observer_cleanup'] = asdict(observer_proof)
                self.state['input_observer'] = self.input_observer.status()
                observer_pending = not observer_complete and observer_proof.error is None
                if observer_complete:
                    self.input_observer = None
                    self.state.pop('input_observer_cleanup_error', None)
                elif observer_proof.error:
                    self.state['input_observer_cleanup_error'] = observer_proof.error
            except Exception as error:
                observer_complete = False
                self.state['input_observer_cleanup_error'] = type(error).__name__
        was_running = self.state['product_running']
        self.state['product_running'] = False
        self._set_owner_live_cache('stopped')
        self._last_dashboard_sync_key = None
        self._last_interrupted_keydown_seq = 0
        self._announced_ui_block_reason = None
        self.state.pop('hotkey_warning', None)
        if was_running:
            try:
                self.record('system', 'product_cycle_stopped', {
                    'generation': self.state['generation'], 'reason': reason})
            except Exception as error:
                self.state['stop_record_error'] = type(error).__name__
        self.publish('product_stopping', required=False)
        if self.dashboard_gate is not None:
            self.dashboard_gate.force_close()
        reset_rc = getattr(self, '_reset_review_cursor', None)
        if callable(reset_rc):
            reset_rc()
        if self.engine is not None:
            self.engine.end_session()
        self.controller = self.engine = None
        self.dashboard = self.dashboard_gate = None
        self.readers = []
        self.companion_readers = []
        eddn = getattr(self, 'eddn_contributor', None)
        if eddn is not None:
            try:
                eddn.close()
            except Exception:
                pass
            self.eddn_contributor = None
        if isinstance(self.provider, UIProvider):
            try:
                self.provider.set_compass_streaming(False)
                self.provider.set_hud_monitoring(False)
                self.provider.set_ship_computer_monitoring(False)
                self.provider.set_orbital_monitoring(False)
                self.provider.set_docking_monitoring(False)
                self.provider.set_combat_survival_monitoring(False)
                self.provider.set_collision_monitoring(False)
                self.provider.set_radar_monitoring(False)
                self.provider.set_onfoot_monitoring(False)
            except Exception:
                pass
        self._hud_monitor_active = False
        self._hud_monitor_topic = 'distance'
        self._hud_monitor_interval_s = 1.25
        self._sc_monitor_active = False
        self._sc_monitor_interval_s = 1.0
        self._awaiting_cockpit_location = False
        self._last_generic_hud_message = None
        self._prev_fsd_jump_flag = False
        self._hyperspace_jump_in_progress = False
        self._hyperspace_tunnel_observed = False
        self._hyperspace_tunnel_ts_ns = 0
        self._pja_native_trigger_ts_ns = 0
        self._pending_fsd_jump_arrival = None
        self._deferred_post_jump_overview = None
        self._native_sc_ready_for_pja = False
        self._current_ship_name = None
        self._docking_computer_active = False
        self._near_body_for_escape = False
        self._fsd_charge_started_mono = None
        self._fsd_charge_last_true_mono = None
        self._escape_align_active = False
        self._escape_align_is_jump = False
        self._escape_probe_active = False
        self._manual_beacon_enabled = False
        self._scoop_auto_beacon_active = False
        self._scoop_auto_suppressed = False
        self._latest_radar_target_pos: tuple[float, float, float] | None = None
        self._latest_radar_target_mono = 0.0
        self._latest_radar_snap = None
        self._latest_radar_snap_mono = 0.0
        self._last_scoop_out_of_cone_snap = None
        self._last_scoop_out_of_cone_mono = 0.0
        self._last_compass_was_inactive = False
        self._last_compass_snap = None
        self._cached_combat_context_active = False
        self._cached_supercruise_active = False
        self._cached_flight_flags = {}
        self._last_beacon_mode_decision = None
        self._last_crosshair_locked = False
        self._cached_engine_target_name = None
        self._interdiction_auto_beacon_active = False
        self._interdiction_auto_suppressed = False
        self._beacon_error_announced = False
        self.flight_monitor.reset()
        self.ship_computer_monitor.reset()
        self.attitude_monitor.reset()
        self.planetary_monitor.reset()
        self._fuel_burn.reset()
        self._prev_fuel_main = None
        self._coalesce_last_mono.clear()
        deferred_buf = getattr(self, '_deferred_onfoot_speech', None)
        if isinstance(deferred_buf, list):
            deferred_buf.clear()
        self._last_sc_destination_drop = False
        self.docking_monitor.reset()
        self.combat_survival_monitor.reset()
        if getattr(self, 'combat_tactical_monitor', None) is not None:
            self.combat_tactical_monitor.reset()
        reset_of = getattr(self, '_reset_onfoot_runtime_state', None)
        if callable(reset_of):
            reset_of()
        self._onfoot_monitor_active = False
        self.obstacle_advisor.reset()
        self.trajectory_recorder.reset()
        self.star_avoidance.reset()
        self._whisper_gate.reset()
        self._orbital_monitor_active = False
        self._orbital_hud_live = False
        self._docking_monitor_active = False
        self._docking_monitor_interval_s = 0.35
        self._docking_granted_active = False
        self._docking_pad_number = None
        self._docking_pad_live = False
        self._docking_error_announced = False
        self._cs_monitor_active = False
        self._cs_monitor_interval_s = 1.1
        self._cs_monitor_read_combat = True
        self._collision_monitor_active = False
        self._collision_monitor_interval_s = 0.28
        self._radar_monitor_active = False
        self._radar_monitor_interval_s = 0.35
        self._latest_heat_pct = None
        self._latest_heat_pct_mono = 0.0
        self._pending_jump_star_class = None
        self._current_system_star_class = None
        self._star_blocks_forward_path = False
        self._ship_destroyed = False
        for q_attr in ('_collision_samples', '_radar_samples', '_onfoot_samples'):
            q = getattr(self, q_attr, None)
            if q is not None:
                self._drain_queue(q)
        td_gal = getattr(self, '_teardown_galaxy_map_state', None)
        if callable(td_gal):
            td_gal(close_snap=True)
        self._proximity_error_announced = False
        self._proximity_error_spoken_beacon = None
        self._last_orbital_pitch_deg = None
        self._orbital_hold_level = False
        self._last_valid_near_planet_mono = 0.0
        self._last_orbital_body_name = None
        if self.post_jump_avoidance is not None:
            try:
                self.post_jump_avoidance.close()
            except Exception:
                pass
            self.post_jump_avoidance = None
        self._drain_queue(self._post_jump_complete_queue)
        self._drain_queue(self._post_jump_abort_queue)
        if self.compass_align is not None:
            try:
                self.compass_align.close()
            except Exception:
                pass
            self.compass_align = None
        self._drain_queue(self._escape_aligned_queue)
        close_fss = getattr(self, '_close_fss', None)
        if callable(close_fss):
            close_fss()
        if self.docking_beacon is not None:
            try:
                self.docking_beacon.close()
            except Exception:
                pass
            self.docking_beacon = None
        if self.proximity_beacon is not None:
            try:
                self.proximity_beacon.close()
            except Exception:
                pass
            self.proximity_beacon = None
            self._proximity_error_spoken_beacon = None
        if getattr(self, 'flight_alert_audio', None) is not None:
            try:
                self.flight_alert_audio.close()
            except Exception:
                pass
            self.flight_alert_audio = None
        if self.horizon_beacon is not None:
            try:
                self.horizon_beacon.close()
            except Exception:
                pass
            self.horizon_beacon = None
        close_ms = getattr(self, '_close_mining_sonar', None)
        if callable(close_ms):
            close_ms()
        reset_mm = getattr(self, '_reset_mining_monitor_state', None)
        if callable(reset_mm):
            reset_mm()
        reset_enh = getattr(self, '_reset_enhanced_beacon_state', None)
        if callable(reset_enh):
            reset_enh(close_soundscape=True)
        if getattr(self, 'combat_audio', None) is not None:
            try:
                self.combat_audio.close()
            except Exception:
                pass
            self.combat_audio = None
        self._combat_audio_error_announced = False
        if self.spatial_beacon is not None:
            try:
                self.spatial_beacon.close()
            except Exception:
                pass
            self.spatial_beacon = None
        close_of = getattr(self, '_close_onfoot_beacon', None)
        if callable(close_of):
            close_of()
        output_complete = True
        if self.speech is not None:
            try:
                output_proof = self.speech.stop(timeout=speech_timeout)
                output_complete = output_proof.get('complete') is True
                self.state['speech_output'] = output_proof
                for result in self.speech.drain_results():
                    self.record('system', result['kind'], result)
                if output_complete:
                    self.speech = None
                    self.state.pop('speech_cleanup_error', None)
            except Exception as error:
                output_complete = False
                self.state['speech_cleanup_error'] = type(error).__name__
        while not self.hotkey_commands.empty():
            self.hotkey_commands.get()
        if self.hotkeys is not None:
            try:
                self.hotkeys.__exit__(None, None, None)
                if self.hotkeys.thread.is_alive():
                    self.state['hotkey_cleanup_error'] = 'hotkey_thread_still_running'
                else:
                    self.state.pop('hotkey_cleanup_error', None)
                    self.hotkeys = None
            except Exception as error:
                self.state['hotkey_cleanup_error'] = type(error).__name__
        if self.provider is not None:
            try:
                proof = self.provider.stop()
                self.cleanup_proof = proof if isinstance(proof, ProviderStopProof) else ProviderStopProof(detail='invalid_stop_proof')
                if self._is_managed_ui_provider(self.provider):
                    self.state['menus'] = self.provider.status()
            except Exception as error:
                self.cleanup_proof = ProviderStopProof(detail=type(error).__name__)
        self._drain_queue(self._flight_hud_samples)
        self._drain_queue(self._ship_computer_samples)
        self._drain_queue(self._orbital_samples)
        self._drain_queue(self._docking_samples)
        self._drain_queue(self._combat_survival_samples)
        for q_attr in ('_collision_samples', '_radar_samples', '_onfoot_samples'):
            q = getattr(self, q_attr, None)
            if q is not None:
                self._drain_queue(q)
        self._latest_radar_target_pos, self._latest_radar_target_mono = None, 0.0
        self._latest_radar_snap, self._latest_radar_snap_mono = None, 0.0
        self._latest_collision_snap, self._latest_collision_snap_mono = None, 0.0
        if callable(reset_enh):
            reset_enh(close_soundscape=True)
        self._last_beacon_mode_decision = None
        self._last_crosshair_locked = False
        acquisition_proof = ProviderStopProof(no_attach_verified=True, recovery_required=False,
                                               detail='acquisition_not_started')
        provider_complete = self.cleanup_proof.complete
        provider_pending = (self._is_managed_ui_provider(self.provider)
            and not provider_complete and self.cleanup_proof.detail == 'worker_still_running'
            and self.provider.status().get('worker_alive') is True
            and self.provider.status().get('reason') == 'stop_requested')
        self.state['menu_acquisition_cleanup'] = asdict(acquisition_proof)
        complete = (self.cleanup_proof.complete and not self.state.get('hotkey_cleanup_error')
                    and output_complete and observer_complete)
        pending_only = ((provider_pending or observer_pending)
                        and (provider_complete or provider_pending)
                        and not self.state.get('hotkey_cleanup_error') and output_complete
                        and (observer_complete or observer_pending))
        self.state.update(instrumentation_restored=self.cleanup_proof.complete, output_requests_stopped=True,
                          output_cleanup_verified=output_complete,
                          cleanup=asdict(self.cleanup_proof), stop_reason=reason, cleanup_pending=pending_only,
                          cleanup_state='complete' if complete else 'pending' if pending_only else 'failed')
        if pending_only:
            text = pick(
                '접근성 안내를 중지했습니다. 수집 작업을 정리하고 있습니다.',
                'Accessibility announcements stopped. Cleaning up observation worker.',
            )
        elif not complete:
            text = pick(
                '접근성 안내를 중지했지만 정리를 확인하지 못했습니다. 복구 관리자를 유지합니다.',
                'Accessibility announcements stopped, but cleanup could not be verified. Retaining recovery broker.',
            )
        elif reason == 'game_exited':
            text = pick(
                '게임이 종료되어 접근성 안내를 중지했습니다.',
                'Game exited; accessibility announcements stopped.',
            )
        elif reason in {'startup_failed', 'resume_failed'} and self.state.get('startup_notice'):
            # A player-fixable startup problem, such as a hotkey taken by another program.
            text = self.state['startup_notice']
        elif reason in {'startup_failed', 'runtime_failed', 'resume_failed'}:
            text = pick(
                '접근성 실행기에 오류가 있어 안내를 중지했습니다. 게임 종료 요청은 보내지 않았습니다.',
                'Accessibility runner encountered an error and stopped announcements. The game was not closed.',
            )
        else:
            text = pick(
                '접근성 안내를 중지했습니다. 게임 종료 요청은 보내지 않았습니다.',
                'Accessibility announcements stopped. The game was not closed.',
            )
        # A successful cancel RPC is not completion. An unfinished marked
        # speech/cancel pair keeps its transport and cannot be bypassed by a
        # second, direct interrupting notice.
        if output_complete:
            notice_key = (self.state['generation'], text)
            if self.stop_notice != notice_key:
                self.notice(text, interrupt=True)
                self.stop_notice = notice_key
            if not pending_only:
                self.transport = None
        if complete:
            self.provider = self.context = None
            self.acquisition_owner_token = None
            if self.state.get('last_error') == 'product_cleanup_unverified':
                self.state['recovered_cleanup_error'] = self.state['last_error']
                self.state['last_error'] = None
        elif not pending_only and self.state.get('last_error') is None:
            self.state['last_error'] = 'product_cleanup_unverified'
        flush_fn = getattr(self.store, 'flush', None)
        if callable(flush_fn):
            try:
                flush_fn()
            except Exception:
                pass
        self.publish(PRODUCT_STOPPED if complete else PRODUCT_RECOVERY, required=False)
        return complete

    def _drain_current_menu_records(self):
        if self._is_managed_ui_provider(self.provider):
            for record in self.provider.drain_records():
                self.record('system', record['kind'], record)

    def _deliver_waiting_menu(self):
        if self.stop.is_set() or not self._is_managed_ui_provider(self.provider):
            return
        messages = self.provider.poll_messages(verified_only=True)
        if messages:
            self.deliver(messages)
            self._drain_current_menu_records()
