"""Product lifecycle worker composing modular runtime mixins.

The broker never sends research input, accepts addresses, or closes the game
on an ordinary stop. Only the same living broker can resume its retained game.
No on-disk identity or historical launch record recreates that capability.
"""
from __future__ import annotations

import os
import queue
import re
import threading
import time
from pathlib import Path

from .. import i18n, runtime_common as common
from ..alarm_settle import AlarmSettle
from ..attitude_monitor import AttitudeSpeechMonitor
from ..celestial_safety import (
    CelestialSafetyArbiter,
    CelestialSituationBuilder,
    VALID_AUDIO_MODES,
    VALID_DETOUR_POLICIES,
    VALID_GUARD_MODES,
)
from ..combat_survival_monitor import CombatSurvivalMonitor
from ..combat_tactical_monitor import CombatTacticalMonitor
from ..docking_monitor import ManualDockingMonitor
from ..enhanced_beacon import EnhancedBeaconRouter, TurnCountdownMonitor
from ..flight_alert_audio import FlightAlertAudio
from ..flight_monitor import CompassWhisperGate, FlightStateMonitor
from ..fuel_estimate import FuelBurnEstimator
from ..galaxy_map_navigator import GalaxyMapNavigator
from ..i18n import pick
from ..launcher_settings import LauncherSettings
from ..mining_monitor import MiningMonitor
from ..obstacle_avoidance import FlightTrajectoryRecorder, ObstacleAvoidanceAdvisor
from ..onfoot_monitor import OnFootMonitor
from ..onfoot_pathfinder import OnFootPathfinder
from ..onfoot_scanner import OnFootScanner
from ..planetary_monitor import PlanetaryFlightMonitor
from ..post_jump_avoidance import normalize_post_jump_behavior
from ..product_provider import ProviderStopProof, UnavailableMenuProvider
from ..ship_computer_monitor import ShipComputerMonitor
from ..spatial_beacon import audio_volume_percent_to_gain, set_synthizer_master_gain
from ..star_avoidance import StarAvoidanceAdvisor
from ..trace import FileLease
from ..windows import HotkeyConflictError, process_identity
from ..windows_input_observer import WindowsInputObserver
from .assists import AssistsMixin
from .constants import PRODUCT_ACTIVE, PRODUCT_RECOVERY, PRODUCT_STOPPED
from .dashboard_helpers import DashboardHelpersMixin
from .dashboard_sync import DashboardSyncMixin
from .dashboard_tactical_sync import DashboardTacticalSyncMixin
from .fss_sync import FssSyncMixin
from .enhanced_beacon_sync import EnhancedBeaconSyncMixin
from .game_attach import GameAttachMixin
from .galaxy_map_mixin import GalaxyMapRuntimeMixin
from .hotkeys import HotkeysMixin
from .lifecycle import LifecycleMixin
from .mining_monitor_sync import MiningMonitorSyncMixin
from .mining_sonar_sync import MiningSonarSyncMixin
from .monitors_flight import FlightMonitorsMixin
from .monitors_onfoot import OnFootMonitorsMixin
from .monitors_tactical import TacticalMonitorsMixin
from .poll_loop import PollLoopMixin
from .radar_compass import RadarCompassMixin
from .session_bootstrap import SessionBootstrapMixin
from .speech_delivery import SpeechDeliveryMixin


class ProductWorker(
    LifecycleMixin,
    GameAttachMixin,
    SessionBootstrapMixin,
    PollLoopMixin,
    DashboardHelpersMixin,
    DashboardSyncMixin,
    DashboardTacticalSyncMixin,
    EnhancedBeaconSyncMixin,
    MiningMonitorSyncMixin,
    MiningSonarSyncMixin,
    AssistsMixin,
    RadarCompassMixin,
    HotkeysMixin,
    GalaxyMapRuntimeMixin,
    SpeechDeliveryMixin,
    FlightMonitorsMixin,
    OnFootMonitorsMixin,
    TacticalMonitorsMixin,
    FssSyncMixin,
):
    JOURNAL_POLL_INTERVAL_S = 0.15
    STATUS_POLL_INTERVAL_S = 0.05
    COMPANION_POLL_INTERVAL_S = 0.25
    COMMAND_POLL_INTERVAL_S = 0.15
    STOP_WATCH_INTERVAL_S = 0.15
    HEARTBEAT_PUBLISH_INTERVAL_S = 2.0
    PUBLISH_RETRY_INTERVAL_S = 0.25
    # Longest transient Status.json gap (fsd_charging_tri is None) that may keep an active
    # escape/jump alignment alive. Real 0-byte write windows recover in ~50-61 ms.
    FSD_CHARGING_GAP_HOLD_S = 1.5
    # Deterministic journal transitions that end an FSD charge (or invalidate Status.json on
    # purpose); any of them releases the transient gap hold immediately.
    _FSD_GAP_HOLD_RELEASE_EVENTS = frozenset({
        'StartJump', 'FSDJump', 'SupercruiseEntry', 'Docked',
        'Died', 'Resurrect', 'LoadGame', 'Shutdown',
    })

    def __init__(self, config: dict, *, provider_factory=None,
                 input_observer_factory=WindowsInputObserver,
                 on_state_change=None):
        if config.get('mode') != 'product' or config.get('observe_existing'):
            raise ValueError(pick(
                '제품 실행에는 새 실행 또는 기존 보유 관리자를 통한 재개가 필요합니다.',
                'Product mode requires a fresh launch or resume through an existing retained broker.',
            ))
        if not re.fullmatch('[A-Za-z0-9_-]{1,128}', str(config.get('session_id', ''))):
            raise ValueError(pick(
                '제품 실행 세션 식별자가 유효하지 않습니다.',
                'Invalid product session identifier.',
            ))
        self.config = config
        self._attach_existing = bool(config.get('attach_existing', False))
        self._last_interrupted_keydown_seq = 0
        self._announced_ui_block_reason = None
        self._auto_launch = bool(config.get('auto_launch', True))
        self._exit_on_stop = bool(config.get('exit_on_stop', False))
        self._on_state_change = on_state_change
        raw_settings = config.get('settings')
        init_settings = (
            raw_settings if isinstance(raw_settings, LauncherSettings)
            else LauncherSettings.from_mapping(raw_settings if isinstance(raw_settings, dict) else None)
        )
        self._language = init_settings.language
        if raw_settings is not None:
            i18n.set_language(init_settings.language)
        self._initial_verbosity = init_settings.verbosity
        self.project = Path(config['project']).resolve()
        self.session = self.project / 'runtime' / 'sessions' / config['session_id']
        self.state = {
            'mode': 'product', 'session_id': config['session_id'], 'session_directory': str(self.session),
            'runner': process_identity(os.getpid()), 'launch_token': config.get('launch_token'),
            'phase': 'preflight', 'started_at': common.now(), 'generation': 0,
            'product_running': False, 'game': None, 'game_owned': False,
            'game_attach_mode': None,
            'owned_game_handle_retained': False, 'game_still_running': None,
            'events': 0, 'speech_requests': 0, 'nvda': 'not_requested',
            'last_error': None, 'held_keys': [], 'input_in_flight': None,
            'menu_semantics': 'unknown', 'menus': UnavailableMenuProvider().status(),
            'stop_policy': 'leave_game_running', 'instrumentation_restored': None,
        }
        self.provider_factory = provider_factory
        self.input_observer_factory = input_observer_factory
        self.input_observer = None
        self.acquisition_owner_token = None
        self.provider = self.context = self.engine = self.controller = None
        self.owned_handle = self.store = self.transport = self.hotkeys = None
        self.speech = None
        self.stop_notice = None
        self.install = self.signature = None
        self.bindings = None
        self.readers = []
        self.companion_readers = []
        self.dashboard = None
        self.dashboard_gate = None
        self.spatial_beacon = None
        self.collider_soundscape = None
        self.combat_audio = None
        self.horizon_beacon = None
        self.docking_beacon = None
        self.proximity_beacon = None
        self.mining_sonar = None
        self.onfoot_beacon = None
        self.onfoot_yaw_tracker = None
        self._onfoot_monitor_interval_s = 0.12
        self.flight_alert_audio = FlightAlertAudio()
        self._horizon_beacon_enabled = init_settings.horizon_beacon_enabled
        self._mining_sonar_enabled = init_settings.mining_sonar_enabled
        self._audio_volume_percent = init_settings.audio_volume_percent
        set_synthizer_master_gain(audio_volume_percent_to_gain(self._audio_volume_percent))
        self._mining_sonar_in_ring = False
        self._mining_sonar_error_announced = False
        self._last_mining_sonar_uni_gen = -1
        self._last_mining_sonar_excluded: frozenset[tuple[int, int]] = frozenset()
        self._last_mining_sonar_active_hold: tuple[int, int] | None = None
        self._pending_mining_sc_texts: list[str] = []
        self._last_mining_ship_sc_key = None
        self.mining_monitor = MiningMonitor()
        self._proximity_audio_enabled = init_settings.proximity_audio_enabled
        self._seamless_post_jump_beacon = init_settings.seamless_post_jump_beacon
        self._celestial_guard_mode = getattr(init_settings, 'celestial_guard_mode', 'balanced')
        if self._celestial_guard_mode not in VALID_GUARD_MODES:
            self._celestial_guard_mode = 'balanced'
        self._beacon_detour_policy = getattr(init_settings, 'beacon_detour_policy', 'auto')
        if self._beacon_detour_policy not in VALID_DETOUR_POLICIES:
            self._beacon_detour_policy = 'auto'
        raw_cam = getattr(init_settings, 'celestial_audio_mode', None)
        self._celestial_audio_mode = (
            raw_cam if raw_cam in VALID_AUDIO_MODES
            else ('auto' if self._proximity_audio_enabled else 'off')
        )
        self._proximity_audio_enabled = (self._celestial_audio_mode != 'off') and bool(self._proximity_audio_enabled)
        self._post_jump_behavior = normalize_post_jump_behavior(
            getattr(init_settings, 'post_jump_behavior', None),
            enabled=init_settings.post_jump_avoidance_enabled,
            seamless_dethrottle_only=init_settings.seamless_post_jump_beacon,
        )
        self._post_jump_avoidance_enabled = (self._post_jump_behavior != 'off')
        self._seamless_post_jump_beacon = (self._post_jump_behavior == 'dethrottle_only')
        self._horizon_error_announced = False
        self._docking_error_announced = False
        self._proximity_error_announced = False
        self._proximity_error_spoken_beacon = None
        self.compass_align = None
        self.post_jump_avoidance = None
        self._eddn_enabled = init_settings.eddn_enabled
        self.eddn_contributor = None
        self._pending_settings_ops: queue.SimpleQueue = queue.SimpleQueue()
        self.flight_monitor = FlightStateMonitor()
        self.ship_computer_monitor = ShipComputerMonitor()
        self.alarm_settle = AlarmSettle()
        self.attitude_monitor = AttitudeSpeechMonitor()
        self.planetary_monitor = PlanetaryFlightMonitor()
        self.docking_monitor = ManualDockingMonitor()
        self.combat_survival_monitor = CombatSurvivalMonitor()
        self.combat_tactical_monitor = CombatTacticalMonitor()
        self.onfoot_scanner = OnFootScanner()
        self.onfoot_monitor = OnFootMonitor()
        self.onfoot_pathfinder = OnFootPathfinder()
        self.obstacle_advisor = ObstacleAvoidanceAdvisor()
        self.trajectory_recorder = FlightTrajectoryRecorder()
        self.star_avoidance = StarAvoidanceAdvisor()
        self.galaxy_map_navigator = GalaxyMapNavigator()
        self.galaxy_map_snap = None
        self.enhanced_router = EnhancedBeaconRouter()
        self.turn_countdown = TurnCountdownMonitor()
        self.celestial_situation_builder = CelestialSituationBuilder()
        self.celestial_safety_arbiter = CelestialSafetyArbiter()
        self._latest_celestial_situation = None
        self._latest_safety_decision = None
        self._prev_safety_threat_off_axis_deg = None
        self._last_celestial_speech_key = None
        self._enhanced_lock = threading.RLock()
        self._latest_enhanced_solution = None
        self._latest_raw_compass_snap = None
        self._latest_raw_compass_snap_mono = 0.0
        self._latest_scoop_reference = None
        self._scoop_filter_beacon = self._scoop_filter_alerts = None
        self._latest_collision_snap = None
        self._latest_collision_snap_mono = 0.0
        self._latest_hud_speed_text: str | None = None
        self._last_sc_impact_mono: float = -1e9
        self._last_fsd_jump_arrival_mono: float = -1e9
        self._native_sc_ready_for_pja = False
        self._prev_collision_impact_state = 0
        self._seamless_beacon_auto_active = False
        self._cached_enhanced_ctx: dict | None = None
        self._enhanced_speech_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._whisper_gate = CompassWhisperGate()
        self._fuel_burn = FuelBurnEstimator()
        self._prev_fuel_main: float | None = None
        self._coalesce_last_mono: dict[str, float] = {}
        self._last_sc_destination_drop = False
        self._flight_hud_samples: queue.SimpleQueue = queue.SimpleQueue()
        self._ship_computer_samples: queue.SimpleQueue = queue.SimpleQueue()
        self._orbital_samples: queue.SimpleQueue = queue.SimpleQueue()
        self._fss_speech: queue.SimpleQueue = queue.SimpleQueue()
        self._fss_lock = threading.RLock()
        self._docking_samples: queue.SimpleQueue = queue.SimpleQueue()
        self._combat_survival_samples: queue.SimpleQueue = queue.SimpleQueue()
        self._collision_samples: queue.SimpleQueue = queue.SimpleQueue()
        self._radar_samples: queue.SimpleQueue = queue.SimpleQueue()
        self._onfoot_samples: queue.SimpleQueue = queue.SimpleQueue()
        self._galaxy_map_samples: queue.SimpleQueue = queue.SimpleQueue()
        self._galaxy_map_snap_results: queue.SimpleQueue = queue.SimpleQueue()
        self._escape_aligned_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._post_jump_complete_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._post_jump_abort_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._hud_monitor_active = False
        self._hud_monitor_topic = 'distance'
        self._hud_monitor_interval_s = 1.25
        self._sc_monitor_active = False
        self._sc_monitor_interval_s = 1.0
        self._awaiting_cockpit_location = False
        self._orbital_monitor_active = False
        self._orbital_hud_live = False
        self._docking_monitor_active = False
        self._docking_monitor_interval_s = 0.35
        self._docking_granted_active = False
        self._docking_pad_number: int | None = None
        self._docking_pad_live = False
        self._cs_monitor_active = False
        self._cs_monitor_interval_s = 1.1
        self._cs_monitor_read_combat = True
        self._collision_monitor_active = False
        self._collision_monitor_interval_s = 0.28
        self._radar_monitor_active = False
        self._radar_monitor_interval_s = 0.35
        self._onfoot_monitor_active = False
        self._latest_humanoid_snap = None
        self._galaxy_map_monitor_active = False
        self._galaxy_map_monitor_interval_s = 0.16
        self._latest_heat_pct: float | None = None
        self._latest_heat_pct_mono: float = 0.0
        self._star_blocks_forward_path = False
        self._ship_destroyed = False
        self._last_orbital_pitch_deg: float | None = None
        self._orbital_hold_level = False
        self._last_valid_near_planet_mono = 0.0
        self._last_orbital_body_name: str | None = None
        self._current_approach_body_id: int | None = None
        self._status_dest_body_id: int | None = None
        self._current_star_body_id: int | None = None
        self._current_star_body_name: str | None = None
        self._current_system_address: int | None = None
        self._star_neighborhood_active: bool = False
        self._star_clear_since_mono: float | None = None
        self._arrival_auto_target: dict | None = None
        self._cached_status_dest: tuple[bool, dict | None] = (False, None)
        self._supercruise_exit_grace_until_mono: float = 0.0
        self._last_generic_hud_message: str | None = None
        self._prev_fsd_jump_flag = False
        self._hyperspace_jump_in_progress = False
        self._hyperspace_tunnel_observed = False
        self._hyperspace_tunnel_ts_ns = 0
        self._pja_native_trigger_ts_ns = 0
        self._pending_fsd_jump_arrival: tuple[str | None, str | None] | None = None
        self._deferred_post_jump_overview: dict | None = None
        self._pending_jump_star_class: tuple[str | None, str] | None = None
        self._current_system_star_class: tuple[str | None, str] | None = None
        self._current_ship_name: str | None = None
        self._docking_computer_active = False
        self._near_body_for_escape = False
        self._fsd_charge_started_mono: float | None = None
        self._fsd_charge_last_true_mono: float | None = None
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
        self._cached_flight_flags: dict = {}
        self._last_beacon_mode_decision = None
        self._last_crosshair_locked = False
        self._cached_engine_target_name: str | None = None
        self._interdiction_auto_beacon_active = False
        self._interdiction_auto_suppressed = False
        self._beacon_error_announced = False
        self._combat_audio_error_announced = False
        self._last_whispered_input_ns = 0
        self._last_whisper_mono = 0.0
        self._last_journal_poll = 0.0
        self._journal_bootstrapped_anchor: tuple[str, tuple[float, float, float]] | None = None
        self._last_status_poll = 0.0
        self._last_native_status_seq = 0
        self._ship_state_req_fail_until = 0.0
        self._universe_req_fail_until = 0.0
        self._last_companion_poll = 0.0
        self._last_publish_mono = 0.0
        self._last_publish_material = None
        self._publish_retry_after_mono = 0.0
        self._last_dashboard_sync_key = None
        self._toggle_binding_cache: dict = {}
        self._launcher_horizons_checked: set[tuple[int, ...]] = set()
        self._on_foot_warning_spoken: bool = False
        self._owner_thread_id = threading.get_ident()
        self._owner_live_lock = threading.Lock()
        self._owner_live_snapshot = None
        self.stop = threading.Event()
        self.stop_transition = threading.Lock()
        self.watcher_done = threading.Event()
        self.hotkey_commands = queue.SimpleQueue()
        self.handled: set[str] = set()
        self.cleanup_proof = ProviderStopProof(no_attach_verified=True, recovery_required=False,
                                              detail='provider_not_started')

    def run(self):
        self._owner_thread_id = threading.get_ident()
        self.session.mkdir(parents=True, exist_ok=True)
        watcher = threading.Thread(target=self.watch_stop, daemon=True)
        with FileLease(self.project / 'runtime' / 'coordinator.lock'):
            watcher.start()
            try:
                try:
                    self.bootstrap()
                    if self.owned_handle is not None:
                        self.pause() if self.stop.is_set() else self.start_cycle()
                except Exception as error:
                    self.stop.set()
                    self.state['last_error'] = str(error)
                    if isinstance(error, HotkeyConflictError):
                        self.state['startup_notice'] = str(error)
                    if self.state.get('launch') and self.owned_handle is None:
                        try:
                            self.adopt_launched_game()
                        except Exception as late_error:
                            self.state['late_launch_error'] = str(late_error)
                    self.pause(reason='startup_failed')
                    if self.state['phase'] != PRODUCT_RECOVERY:
                        self.publish('failed', required=False)
                last_publish = self._last_publish_mono
                last_material = self._last_publish_material
                last_command_poll = 0.0
                last_command_phase = None
                while self.owned_handle is not None:
                    menu_publication = None
                    try:
                        if (self.stop.is_set() and self.state['product_running']
                                and self._input_exit_transition() is not None):
                            self.pause()
                        observation = self.retained_game()
                        if observation['status'] == 'owner_exit_pending':
                            self._publish_input_exit_pending()
                            time.sleep(.05)
                            continue
                        if observation['status'] == 'exited':
                            cleaned = self.pause(reason='game_exited')
                            if cleaned:
                                self.publish('closed' if observation['exit_code'] == 0 else 'failed')
                            break
                        if observation['status'] != 'running':
                            raise RuntimeError(pick(
                                '보유 게임의 생존 상태를 확인하지 못했습니다.',
                                'Could not confirm liveness of the retained game.',
                            ))
                        if self.stop.is_set() and self.state['product_running']:
                            self.pause()
                        now_loop = time.monotonic()
                        cur_phase = self.state['phase']
                        ran_commands = False
                        if (last_command_poll == 0.0
                                or cur_phase != PRODUCT_ACTIVE
                                or cur_phase != last_command_phase
                                or (now_loop - last_command_poll) >= self.COMMAND_POLL_INTERVAL_S):
                            self.process_commands()
                            last_command_poll = now_loop
                            last_command_phase = self.state['phase']
                            ran_commands = True
                        if (self._exit_on_stop and self.stop.is_set()
                                and self.state['phase'] in {PRODUCT_STOPPED, 'failed'}
                                and self.cleanup_proof.complete):
                            if self.state['phase'] == PRODUCT_STOPPED:
                                self.publish('closed', required=False)
                            break
                        if self.state['phase'] == PRODUCT_RECOVERY:
                            self.pause(reason='recovery_retry', speech_timeout=.05)
                        if self._is_managed_ui_provider(self.provider):
                            menu_publication = self.provider.publication_ready
                            # Work published before this clear is available to poll.
                            menu_publication.clear()
                        self.poll(throttle_official=True, _owner_verified=not ran_commands)
                    except Exception as error:
                        first_failure = self.state.get('last_error') != str(error) or self.state['product_running']
                        self.state['last_error'] = str(error)
                        if first_failure:
                            self.pause(reason='runtime_failed')
                            if self.state['phase'] != PRODUCT_RECOVERY:
                                self.publish('failed', required=False)
                        if (self._exit_on_stop and self.stop.is_set()
                                and self.state['phase'] == 'failed'
                                and self.cleanup_proof.complete):
                            break
                    now_pub = time.monotonic()
                    material = self._material_state_key()
                    heartbeat_due = (
                        (now_pub - max(last_publish, self._last_publish_mono)) >= self.HEARTBEAT_PUBLISH_INTERVAL_S
                    )
                    retry_ready = now_pub >= self._publish_retry_after_mono
                    if retry_ready and (
                        material != last_material
                        or heartbeat_due
                        or self._publish_retry_after_mono > 0.0
                    ):
                        if self.publish(required=False):
                            last_publish = self._last_publish_mono
                            last_material = material
                            self._publish_retry_after_mono = 0.0
                        else:
                            self._publish_retry_after_mono = time.monotonic() + self.PUBLISH_RETRY_INTERVAL_S
                    if menu_publication is None:
                        time.sleep(.05)
                    else:
                        menu_publication.wait(.015)
                if self.owned_handle is None and self.state['phase'] != 'failed':
                    # A stop before Play still deserves its terminal receipt.
                    self.process_commands()
                    if self.pause(reason='bootstrap_stopped'):
                        self.publish('closed', required=False)
            finally:
                self.stop.set()
                if (self.provider is not None or self.state['product_running']
                        or self.hotkeys is not None or self.transport is not None
                        or self.input_observer is not None):
                    terminal = self.state['phase']
                    if self.pause(reason='worker_finally') and terminal in {'closed', 'failed'}:
                        self.publish(terminal, required=False)
                # An unverified provider cleanup must not destroy its recovery
                # owner. Keep the exact capability alive; stop can retry the
                # provider's supervised cleanup. No PID-based kill is added.
                self.maintain_recovery()
                self.watcher_done.set()
                watcher.join(1)
                if self.owned_handle is None and self.state['phase'] == PRODUCT_STOPPED:
                    self.publish('closed', required=False)
                if self.owned_handle is not None:
                    try:
                        final_game = self.retained_game()
                        if final_game['status'] == 'exited':
                            self.publish('closed' if final_game['exit_code'] == 0 else 'failed', required=False)
                    except Exception as error:
                        self.state['final_game_check_error'] = type(error).__name__
                    try:
                        self.owned_handle.close()
                    except Exception as error:
                        self.state['handle_close_error'] = type(error).__name__
                    else:
                        self.state['owned_game_handle_retained'] = False
                if self.store is not None:
                    try:
                        self.store.close()
                    except Exception as error:
                        self.state['store_close_error'] = type(error).__name__
                self.publish(required=False)


def run_product_worker(config: dict):
    ProductWorker(config).run()
