"""ProductWorker session bootstrap and active monitoring cycle startup."""
from __future__ import annotations

import os
import threading
import time
import uuid
from dataclasses import asdict
from pathlib import Path

from native.core.location_types import (
    LT_TYPE_LANDABLE_PLANET,
    LT_TYPE_PLANET,
    LT_TYPE_SURFACE_PORT,
    LT_TYPE_SURFACE_SETTLEMENT,
)
from native.hubs.build_support import native_data_flow_kinds
from .. import runtime_common as common
from ..accessibility import AccessibilityEngine
from ..assistive_controls import AssistiveController
from ..dashboard import ShipDashboard
from ..dashboard_input import DashboardKeyGate
from ..desktop import Desktop, DesktopCancelled, is_live_horizons_product
from ..eddn_contributor import EddnContributor
from ..environment import discover_install, journal_directory, read_bindings
from ..flight_alert_audio import FlightAlertAudio
from ..i18n import pick, t
from ..official_data import OfficialClockSync
from ..official_ingress import OFFICIAL_RECEIPT_CONTRACT
from ..post_jump_avoidance import PostJumpAvoidanceAssist
from ..product_provider import ProductContext, ProviderStopProof
from ..speech_service import SpeechService
from ..trace import TraceStore
from ..ui import UIProvider
from ..windows import processes
from ..windows_input_observer import WindowsInputObserver
from .constants import PRODUCT_ACTIVE
from .celestial_safety_sync import _reset_celestial_safety_state
from .game_attach import _verify_session_executable
from .lifecycle import _prune_old_sessions
from .official_readers import select_official_readers


def startup_notice() -> str:
    """First words a player hears once the mod is running."""
    return pick(
        'Elite Dangerous Access가 켜졌습니다. 도움말은 컨트롤 알트 F9를 누르세요.',
        'Elite Dangerous Access is on. Press Control Alt F9 for help.',
    )


class SessionBootstrapMixin:
    def bootstrap(self):
        self.publish()
        self.install = discover_install(self.config.get('install_root'))
        self.state['build_id'] = self.install['build_id']
        self.signature = _verify_session_executable(self, Path(self.install['executable']), self.install['build_id'])
        if self.install['present_additions']:
            raise RuntimeError(pick(
                '설치 폴더에 추가 DLL이 있어 제품 실행을 중단했습니다.',
                'Unexpected extra DLL found in the install folder; product launch aborted.',
            ))
        _prune_old_sessions(self.project / 'runtime' / 'sessions', current_session_id=self.state['session_id'])
        self.store = TraceStore(
            self.session,
            self.install['build_id'],
            self.state['session_id'],
            durable=False,
            enable_index=False,
            max_bytes=128 * 1024 * 1024,
        )
        self.state['trace_path'] = str(self.store.path)
        bindings = read_bindings(install_root=Path(self.install['install_root']))
        self.bindings = bindings
        common.atomic_json(self.session / 'environment.json', {'install': self.install, 'bindings': bindings})
        existing = processes('EliteDangerous64.exe')
        if existing:
            if not self._attach_existing:
                raise RuntimeError(pick(
                    '보유 관리자가 없는 기존 게임에는 연결하지 않습니다. 게임을 종료한 뒤 다시 시작하십시오.',
                    'Will not attach to an existing game without a retained broker. Close the game and start again.',
                ))
            if self.stop.is_set():
                return
            self.prepare_output()
            if self.stop.is_set():
                return
            self.attach_running_game(existing)
            return
        if not self._auto_launch:
            if self.stop.is_set():
                return
            self.prepare_output()
            if self.stop.is_set():
                return
            self.publish('waiting_for_game')
            while not self.stop.is_set():
                found = processes('EliteDangerous64.exe')
                if found:
                    self.attach_running_game(found)
                    return
                if (time.monotonic() - self._last_publish_mono) >= self.HEARTBEAT_PUBLISH_INTERVAL_S:
                    self.publish('waiting_for_game', required=False)
                self.stop.wait(0.5)
            return
        if self.stop.is_set():
            return
        self.prepare_output()
        if self.stop.is_set():
            return
        desktop = Desktop(self.project)
        self.publish('launching')
        self.notice(pick('런처 상태를 확인하고 있습니다.', 'Checking launcher status.'))
        try:
            launcher = desktop.launcher(self.install['launcher'], stop=self.stop)
            if self.stop.is_set():
                return
            launcher_state = desktop.call('inspect', launcher, stop=self.stop)
        except DesktopCancelled:
            if not self.stop.is_set():
                raise
            return  # No Play request exists; run() performs normal output cleanup.
        self.state['launcher'] = {'identity': launcher, 'observation': launcher_state,
                                  'observed_at': common.now()}
        self.record('system', 'launcher_observation', self.state['launcher'])
        if launcher_state.get('kind') == 'launcher_login_required':
            self.state['required_user_action'] = 'launcher_login'
            self.notice(pick(
                '런처 로그인이 필요합니다. 런처에서 직접 로그인한 뒤 접근성 실행기를 다시 시작하십시오.',
                'Launcher login required. Log in directly in the launcher, then start the accessibility runner again.',
            ))
            self.publish('authentication_required')
            raise RuntimeError('launcher_authentication_required')
        product, button = launcher_state.get('product'), launcher_state.get('button')
        kind = launcher_state.get('kind')
        if kind == 'launcher_versions_page' or (
            kind == 'launcher' and isinstance(product, str) and product and not is_live_horizons_product(product)
        ):
            self.notice(t(
                '선택 제품이 {product}입니다. Live Horizons로 자동 전환합니다.',
                'Selected product is {product}. Switching automatically to Live Horizons.',
                product=product or 'Odyssey',
            ))
            try:
                switch_result = desktop.ensure_live_horizons(
                    launcher,
                    stop=self.stop,
                    initial_state=launcher_state,
                    wait_for_play=True,
                )
            except DesktopCancelled:
                if not self.stop.is_set():
                    raise
                return
            raw_obs = switch_result.get('observation') if isinstance(switch_result, dict) else None
            launcher_state = raw_obs if isinstance(raw_obs, dict) else {}
            raw_prev = switch_result.get('previous_product') if isinstance(switch_result, dict) else None
            previous_product = raw_prev if isinstance(raw_prev, str) and raw_prev else product
            self.state['launcher'] = {'identity': launcher, 'observation': launcher_state,
                                      'observed_at': common.now()}
            self.record('system', 'launcher_horizons_switched', {
                'identity': launcher,
                'previous_product': previous_product,
                'observation': launcher_state,
            })
            product, button = launcher_state.get('product'), launcher_state.get('button')
        elif (
            kind == 'launcher'
            and is_live_horizons_product(product)
            and isinstance(button, str)
            and button.casefold() == 'play'
            and launcher_state.get('enabled') is False
        ):
            try:
                launcher_state = desktop.wait_for_play_ready(
                    launcher,
                    launcher_state,
                    stop=self.stop,
                )
            except DesktopCancelled:
                if not self.stop.is_set():
                    raise
                return
            self.state['launcher'] = {'identity': launcher, 'observation': launcher_state,
                                      'observed_at': common.now()}
            product, button = launcher_state.get('product'), launcher_state.get('button')
        if (launcher_state.get('kind') != 'launcher' or not isinstance(product, str)
                or not product or not isinstance(button, str) or not button
                or type(launcher_state.get('enabled')) is not bool):
            raise RuntimeError(pick(
                '런처의 제품·작업 버튼 상태를 확인하지 못했습니다.',
                'Could not verify launcher product and action button state.',
            ))
        self.notice(t(
            '선택 제품 {product}. 런처 버튼 {button}. {avail}',
            'Selected product {product}. Launcher button {button}. {avail}',
            product=product,
            button=button,
            avail=pick('사용할 수 있습니다.', 'Available.') if launcher_state['enabled'] else pick('현재 사용할 수 없습니다.', 'Currently unavailable.'),
        ))
        if button.casefold() != 'play' or not launcher_state['enabled']:
            # Preserve the exact accessible label. A missing Play button does
            # not establish login/update state and never authorizes activation.
            raise RuntimeError(t(
                '런처가 게임 실행 준비 상태가 아닙니다. 현재 작업: {button}',
                'Launcher is not ready to start the game. Current action: {button}',
                button=button,
            ))
        _verify_session_executable(self, Path(self.install['executable']), self.install['build_id'], self.signature)
        before = processes('EliteDangerous64.exe')
        if before:
            raise RuntimeError(pick(
                'Play 직전에 기존 게임이 나타나 실행하지 않았습니다.',
                'An existing game appeared just before Play; launch aborted.',
            ))
        self.state['launch'] = {'id': uuid.uuid4().hex, 'launcher': launcher,
                                'requested_at': common.now(), 'requested_filetime': common.current_filetime(),
                                'preexisting_games': before, 'executable': self.install['executable']}
        self.publish('launching')
        # An error after dispatch can still create the process. The caller
        # performs bounded late-launch ownership observation before releasing.
        if self.stop.is_set():
            self.state.pop('launch', None)
            return
        response = desktop.call('play', launcher, stop=self.stop)
        self.record('system', 'launcher_observation', {'identity': launcher, 'observation': response,
                    'uia_verified': response.get('kind') == 'launcher' and response.get('enabled') is True
                    and response.get('button', '').casefold() == 'play'
                    and is_live_horizons_product(response.get('product'))})
        self.record('input', 'launcher_play_requested', {'launch': self.state['launch'], 'response': response})
        self.adopt_launched_game()

    def start_cycle(self):
        self._owner_thread_id = threading.get_ident()
        if not self.cleanup_proof.complete or self.speech is not None or self.input_observer is not None:
            raise RuntimeError(pick(
                '이전 관측의 복원을 확인하기 전에는 재개하지 않습니다.',
                'Will not resume until restoration of the previous observation cycle is verified.',
            ))
        # A new cycle must not repeat an older cycle's startup failure reason.
        self.state.pop('startup_notice', None)
        # Clear only the previous, stopped cycle before doing any slow work.
        # Initial bootstrap already has a live emergency hotkey; its signal
        # must never be cleared. The marker watcher shares this transition.
        with self.stop_transition:
            resuming = self.state['generation'] > 0
            self.state['generation'] += 1
            if resuming:
                self.stop.clear()
        self.publish('product_starting')
        if self.stop.is_set():
            self.pause()
            return False
        if self.retained_game()['status'] != 'running':
            raise RuntimeError(pick(
                '보유한 게임이 실행 중임을 확인하지 못했습니다.',
                'Could not confirm that the retained game is still running.',
            ))
        _verify_session_executable(self, Path(self.install['executable']), self.install['build_id'], self.signature)
        if self.stop.is_set():
            self.pause()
            return False
        self.context = ProductContext.current(self.install['build_id'], self.state['session_id'],
                                              self.state['generation'], self.state['game'])
        self.acquisition_owner_token = uuid.uuid4().hex
        self._build_support_announced = False
        if self.provider_factory is not None:
            self.provider = self.provider_factory()
        else:
            self.provider = UIProvider(self.project, host_check=self.acquisition_host_check)
        if callable(getattr(self.provider, 'set_verbosity', None)):
            self.provider.set_verbosity(self._initial_verbosity)

        build_id = self.install.get('build_id') if isinstance(self.install, dict) else None
        native_kinds = (
            native_data_flow_kinds(build_id) if isinstance(self.provider, UIProvider) else frozenset()
        )
        jdir = journal_directory()
        self._status_json_path = jdir / 'Status.json'
        if getattr(self, 'eddn_contributor', None) is not None:
            try:
                self.eddn_contributor.close()
            except Exception:
                pass
        self.eddn_contributor = EddnContributor(
            enabled=bool(getattr(self, '_eddn_enabled', False)),
            journal_dir=jdir,
        )
        self.state['eddn'] = self.eddn_contributor.status()
        self._clock_sync = OfficialClockSync()
        # Per kind: game memory when this build has its tables, otherwise the official files.
        self.readers, self.companion_readers = select_official_readers(
            native_kinds,
            journal_dir=jdir,
            clock_sync=self._clock_sync,
            provider=self.provider,
            executable_path=self.install['executable'],
            latest_data_flow_snapshot=self._latest_data_flow_snapshot,
            status_enrichment=self._native_status_enrichment,
        )
        self._last_journal_poll = 0.0
        self._last_status_poll = 0.0
        self._last_native_status_seq = 0
        self._ship_state_req_fail_until = 0.0
        self._universe_req_fail_until = 0.0
        self._last_companion_poll = 0.0
        self._last_dashboard_sync_key = None
        self._last_dashboard_gate_cfg = None
        self._last_dashboard_gate_cfg_gate = None
        self._toggle_binding_cache.clear()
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
        self._pending_jump_star_class = None
        self._current_system_star_class = None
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
        self._combat_audio_error_announced = False
        reset_enh = getattr(self, '_reset_enhanced_beacon_state', None)
        if callable(reset_enh):
            reset_enh(close_soundscape=True)
        _reset_celestial_safety_state(self, reset_bypass=True)
        if getattr(self, 'flight_alert_audio', None) is None:
            self.flight_alert_audio = FlightAlertAudio()
        self.flight_monitor.reset()
        self.ship_computer_monitor.reset()
        self.attitude_monitor.reset()
        self.planetary_monitor.reset()
        for mon_attr in (
            'docking_monitor', 'combat_survival_monitor', 'obstacle_advisor',
            'trajectory_recorder', 'star_avoidance', 'combat_tactical_monitor',
        ):
            mon = getattr(self, mon_attr, None)
            if mon is not None:
                mon.reset()
        reset_of = getattr(self, '_reset_onfoot_runtime_state', None)
        if callable(reset_of):
            reset_of()
        self._onfoot_monitor_active = False
        self._fuel_burn.reset()
        self._prev_fuel_main = None
        self._coalesce_last_mono.clear()
        self._last_sc_destination_drop = False
        self._orbital_monitor_active = False
        self._orbital_hud_live = False
        self._last_orbital_pitch_deg = None
        self._orbital_hold_level = False
        self._last_valid_near_planet_mono = 0.0
        self._last_orbital_body_name = None
        self._drain_queue(self._flight_hud_samples)
        self._drain_queue(self._ship_computer_samples)
        self._drain_queue(self._orbital_samples)
        self._drain_queue(self._docking_samples)
        self._drain_queue(self._combat_survival_samples)
        for q_attr in ('_collision_samples', '_radar_samples'):
            q = getattr(self, q_attr, None)
            if q is not None:
                self._drain_queue(q)
        self._drain_queue(self._escape_aligned_queue)
        self._drain_queue(self._post_jump_complete_queue)
        self._drain_queue(self._post_jump_abort_queue)
        self.engine = AccessibilityEngine(live=True, expected_build_id=self.install['build_id'],
                                          expected_session_id=self.state['session_id'])
        if callable(getattr(self.engine, 'set_official_clock_offset', None)):
            self.engine.set_official_clock_offset(self._clock_sync.offset_seconds)
        for source, reader in self.readers:
            self.engine.bind_official_reader(source, reader.reader_run_id)
        self.controller = AssistiveController(self.engine, mode='product')
        self.controller.verbosity = self._initial_verbosity
        if getattr(self.controller, '_ship_feedback', None) is not None:
            self.controller._ship_feedback.post_jump_avoidance_enabled = self._post_jump_avoidance_enabled
            self.controller._ship_feedback.seamless_post_jump_beacon = bool(
                getattr(self, '_seamless_post_jump_beacon', True)
            )
        if self.bindings is None and self.install is not None and self.install.get('install_root'):
            try:
                self.bindings = read_bindings(install_root=Path(self.install['install_root']))
            except OSError:
                self.bindings = None
        self.dashboard = ShipDashboard(
            self.engine,
            bindings=self.bindings,
            post_jump_avoidance_getter=self._get_post_jump_avoidance_enabled,
            on_toggle_post_jump_avoidance=self._toggle_post_jump_avoidance,
            celestial_settings_getter=getattr(self, '_get_celestial_settings', None),
            on_cycle_celestial_setting=getattr(self, '_cycle_celestial_setting', None),
            runtime_module_faults_getter=self.ship_computer_monitor.runtime_module_faults,
            ship_messages_getter=self.ship_computer_monitor.recent_messages,
            orbital_snapshot_getter=self._latest_orbital_snapshot,
            ui_root_snapshot_getter=self._latest_ui_root_snapshot,
            ship_state_snapshot_getter=getattr(self, '_latest_ship_state_snapshot', None),
            universe_snapshot_getter=getattr(self, '_latest_universe_snapshot', None),
            data_flow_snapshot_getter=getattr(self, '_latest_data_flow_snapshot', None),
            humanoid_snapshot_getter=getattr(self, '_latest_humanoid_snapshot', None),
        )
        self.cleanup_proof = ProviderStopProof(detail='provider_start_pending')
        toggle_vk, require_alt = self._resolve_toggle_binding('ship')
        wake_event = getattr(self.provider, 'publication_ready', None)
        self.dashboard_gate = DashboardKeyGate(wake_event=wake_event, toggle_vk=toggle_vk, require_alt=require_alt)
        if self._is_managed_ui_provider(self.provider):
            observer_kwargs = dict(
                owner_check=self._input_owner_verdict,
                owner_exit_check=self._input_owner_exit_verdict,
                stop=self.stop,
            )
            if (self.input_observer_factory is WindowsInputObserver
                    or (isinstance(self.input_observer_factory, type)
                        and issubclass(self.input_observer_factory, WindowsInputObserver))):
                observer_kwargs['dashboard_gate'] = self.dashboard_gate
                if not isinstance(self.provider, UIProvider):
                    observer_kwargs['_clock_ns'] = time.monotonic_ns
            self.input_observer = self.input_observer_factory(
                self.context, self.owned_handle, **observer_kwargs,
            )
            self.provider.bind_input_gate(self.input_observer.gate)
            if wake_event is not None and hasattr(self.input_observer.gate, 'set_keydown_wake'):
                self.input_observer.gate.set_keydown_wake(wake_event)
            self.state['input_observer'] = self.input_observer.start()
            if self.state['input_observer'].get('error'):
                raise RuntimeError('product_input_observer_start_failed')
        avoid_clock = (
            self.input_observer.gate.clock_ns
            if self.input_observer is not None
            else time.perf_counter_ns
        )
        self.post_jump_avoidance = PostJumpAvoidanceAssist(
            key_sender=self._send_align_key,
            human_input_probe=getattr(self, '_flight_steering_probe', None) or getattr(self, '_human_input_probe', None),
            on_complete=self._on_post_jump_complete,
            on_abort=self._on_post_jump_abort,
            bindings=self.bindings,
            enabled=self._post_jump_avoidance_enabled,
            seamless_dethrottle_only=bool(getattr(self, '_seamless_post_jump_beacon', True)),
            behavior=getattr(self, '_post_jump_behavior', None),
            clock_ns=avoid_clock,
        )
        if jdir is not None:
            boot_gal = getattr(self, '_bootstrap_galaxy_anchor_from_latest_journal', None)
            if callable(boot_gal):
                boot_gal(jdir)
            # The RAM Loadout snapshot supplies ship name and fuel capacity when it is native.
            if 'loadout' not in native_kinds:
                self._bootstrap_ship_from_latest_journal(jdir)
        self.state['post_jump_avoidance'] = self.post_jump_avoidance.status()
        self.provider.start(self.context, owned_handle=self.owned_handle, stop=self.stop)
        self.state['menus'] = self.provider.status()
        self.state['menu_acquisition'] = {'owner': type(self.provider).__name__,
                                           'separate_diagnostic_worker': False}
        self.state['menu_semantics'] = 'unknown'
        if self.stop.is_set():
            self.pause()
            return False
        self.prepare_output()
        if self.stop.is_set():
            self.pause()
            return False
        self.state.update(product_running=True, last_error=None, instrumentation_restored=None,
                          output_requests_stopped=False)
        self._last_interrupted_keydown_seq = 0
        if self.transport is not None:
            self.speech = SpeechService(
                self.transport,
                is_current=self.message_is_current,
                on_message_started=self.message_started,
                on_message_finished=self.message_finished,
                on_focus_interrupted=self.message_interrupted,
            )
        warning = getattr(self.hotkeys, 'warning', None)
        self.state['hotkey_warning'] = warning
        self.publish(PRODUCT_ACTIVE)
        self.record('system', 'product_cycle_started', {'context': asdict(self.context), 'menus': self.state['menus'],
                    'official_receipt_contract': OFFICIAL_RECEIPT_CONTRACT})
        self.notice(startup_notice())
        if warning:
            # Some of Ctrl+Alt+F9 to F11 are held by another program; say which after the ready line.
            self.notice(warning)
        return True

    @staticmethod
    def _clean_enrichment_text(raw: object) -> str:
        if not isinstance(raw, str):
            return ''
        text = raw.strip()
        if not text or text.startswith('$') or text.startswith('&'):
            return ''
        return text

    def _native_status_enrichment(self) -> dict[str, object] | None:
        """Enrich native RAM Status payloads with live Destination and BodyName from RAM hubs."""
        extra: dict[str, object] = {}
        ship_snap = self._latest_ship_state_snapshot()
        df_snap = self._latest_data_flow_snapshot()
        nav_t = getattr(ship_snap, 'nav_target', None) if ship_snap is not None else None
        loc = getattr(df_snap, 'location_route', None) if df_snap is not None else None

        dest_name = ''
        raw_bid: int | None = None
        if nav_t is not None and getattr(nav_t, 'has_locked_target', False):
            raw_tn = getattr(nav_t, 'target_name', '')
            if isinstance(raw_tn, str) and raw_tn.strip():
                dest_name = raw_tn.strip()
            ba = getattr(nav_t, 'body_address', 0)
            if type(ba) is int and ba > 0:
                raw_bid = ba
        if not dest_name and loc is not None:
            raw_dn = getattr(loc, 'destination_name', '')
            if isinstance(raw_dn, str) and raw_dn.strip():
                dest_name = raw_dn.strip()
        if raw_bid is None and loc is not None:
            dbid = getattr(loc, 'destination_body_id', None)
            if type(dbid) is int and dbid > 0:
                raw_bid = dbid

        if dest_name:
            dest: dict[str, object] = {'Name': dest_name}
            if raw_bid is not None:
                if raw_bid >= (1 << 55):
                    dest['Body'] = (raw_bid >> 55) & 0x1FF
                    dest['System'] = raw_bid & ((1 << 55) - 1)
                elif raw_bid <= 511:
                    dest['Body'] = raw_bid
            extra['Destination'] = dest

        raw_flags = getattr(getattr(ship_snap, 'status', None), 'flags', None)
        has_lat_long = (
            isinstance(raw_flags, int)
            and not isinstance(raw_flags, bool)
            and bool(raw_flags & (1 << 21))
        )

        cur_sys = ''
        cur_body = ''
        journal_cleared_body = False
        engine = getattr(self, 'engine', None)
        if engine is not None:
            read_val = getattr(self, '_read_valid_state', None)
            if callable(read_val):
                sys_val = read_val('location.system')
                if isinstance(sys_val, str):
                    cur_sys = self._clean_enrichment_text(sys_val)
            read_state = getattr(engine, 'read_state', None)
            if callable(read_state):
                try:
                    body_entry = read_state('location.body')
                except Exception:
                    body_entry = None
                if body_entry is not None:
                    ev_status = getattr(body_entry, 'status', None)
                    ev_val = getattr(body_entry, 'value', None)
                    ev_src = getattr(body_entry, 'source', None)
                    if ev_status == 'current' and isinstance(ev_val, str):
                        cur_body = self._clean_enrichment_text(ev_val)
                    elif ev_val is None and (
                        ev_src == 'journal'
                        or any(
                            getattr(ev, 'source', None) == 'journal'
                            and getattr(ev, 'value', None) is None
                            and not getattr(ev, 'invalidated', False)
                            for ev in (getattr(body_entry, 'evidence', ()) or ())
                        )
                    ):
                        journal_cleared_body = True

        body_name = ''
        if loc is not None:
            loc_bn = self._clean_enrichment_text(getattr(loc, 'body_name', ''))
            loc_sys = self._clean_enrichment_text(getattr(loc, 'star_system', ''))
            sys_ok = (not cur_sys) or (not loc_sys) or (loc_sys.casefold() == cur_sys.casefold())
            body_ok = (not cur_body) or (loc_bn.casefold() == cur_body.casefold())
            if loc_bn and sys_ok and body_ok and not journal_cleared_body:
                body_name = loc_bn

        if not body_name and has_lat_long and nav_t is not None and getattr(nav_t, 'has_locked_target', False):
            lt_type = getattr(nav_t, 'target_type_code', None)
            cand = ''
            if lt_type in (LT_TYPE_SURFACE_PORT, LT_TYPE_SURFACE_SETTLEMENT):
                cand = self._clean_enrichment_text(getattr(nav_t, 'target_type_token', ''))
            elif lt_type in (LT_TYPE_LANDABLE_PLANET, LT_TYPE_PLANET):
                cand = self._clean_enrichment_text(getattr(nav_t, 'target_name', ''))
            if cand and (not cur_body or cand.casefold() == cur_body.casefold()):
                body_name = cand

        if body_name:
            extra['BodyName'] = body_name
        return extra or None
