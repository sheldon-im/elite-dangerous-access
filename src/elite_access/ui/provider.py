"""Lightweight unified Scaleform UI observation provider.

Host-owned read-only collector worker using native.scaleform. Verifies the game
EXE build ID and collector binary SHA-256 once on session open, wakes
immediately on InputEpochGate or GuiFocus changes, and emits concise, fresh
SpeechMessages.
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict
from pathlib import Path
import threading
import time
import uuid

from ..i18n import pick
from ..input_observation import InputEpochGate, _UIInputStamp
from ..product_provider import HostContextProof, ProductContext, ProviderStopProof
from ..protocol import SpeechMessage
from .fss_polling import FssPollingMixin
from .messages import MessagesMixin
from .monitor_polling import MonitorPollingMixin
from .polling import PollingMixin, _HostVerificationError, _ProviderStopped
from .reader import _DefaultScaleformReader
from .request_polling import RequestPollingMixin
from .snapshots import SnapshotsMixin
from .transitions import TransitionsMixin


class UIProvider(
    PollingMixin,
    RequestPollingMixin,
    MonitorPollingMixin,
    TransitionsMixin,
    SnapshotsMixin,
    MessagesMixin,
    FssPollingMixin,
):
    """Single-worker Scaleform UI provider for menus, options, dialogs, and cockpit panels."""

    owns_acquisition = True
    MAX_CURRENT_AGE_NS = 1_500_000_000
    IDLE_POLL_SECONDS = 0.22
    SETTLE_POLL_SECONDS = 0.004
    SUBMENU_TRANSITION_CONFIRM_S = 0.12
    # How long a row with a new number and the previous row's name is checked again before it is spoken.
    # Our own choice: in ten sessions of play the right name was there at the next read, 0.04 to 0.06 s later.
    LIST_ROW_CONFIRM_S = 0.08
    SUBMENU_TRANSITION_POLL_SECONDS = 0.02
    # Max consecutive deferrals of a transient cockpit empty-section fallback per input/GuiFocus
    # epoch (~12 x 25 ms plus reads). A live tab switch showed no focused row until ~250 ms
    # after 4 deferrals ran out, and was announced as 'No items' under the wrong tab name.
    EMPTY_SECTION_MAX_DEFERS = 12
    HELD_SCROLL_POLL_SECONDS = 0.032
    ABSENT_POLL_SECONDS = 0.30
    ONFOOT_HOLD_UI_POLL_SECONDS = 0.06
    COMPASS_POLL_SECONDS = 0.05

    def __init__(self, project: Path | str, *, host_check, _reader_factory=None) -> None:
        self.project = Path(project)
        self._host_check = host_check
        self._reader_factory = _reader_factory or (lambda proj: _DefaultScaleformReader(proj))
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._wake = threading.Event()
        self.publication_ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._reader = None
        self._context: ProductContext | None = None
        self._owned_handle = None
        self._host_stop: threading.Event | None = None
        self._owner_token: str | None = None
        self._input_gate = None
        self._input_epoch_seen: int | None = None
        self._ui_press_epoch_seen: tuple[int, int] | None = None
        self._gui_focus: int | None = None
        self._gui_focus_epoch: int = 0
        self._verbosity: str = 'normal'
        self._paused_for_dashboard = False
        self._run_id = uuid.uuid4().hex
        self._seq = 0
        self._reason = 'not_started'
        self._last_observed_reason: str | None = None
        self._focus_read_count: int = 0
        self._native_status_last_error: str | None = None
        self._error_type: str | None = None
        self._proof = ProviderStopProof(
            no_attach_verified=True, recovery_required=False, detail='ui_provider_not_started',
        )
        self._current_snapshot = None
        self._current_ui_root = None
        self._current_completed_ns: int | None = None
        self._current_stamp = None
        self._current_message: SpeechMessage | None = None
        self._pending: SpeechMessage | None = None
        self._in_text_input: bool = False
        self._on_map_canvas: bool = False
        self._announced_sig = None
        self._prev_announced = None
        self._prev_announced_ui_root = None
        self._pre_start_announced = None
        self._last_started_message = None
        self._last_started_sig = None
        self._last_started_rollback = None
        self._last_started_mono = 0.0
        self._absent_streak = 0
        self._cockpit_ui_absent_confirmed = False
        self._settle_retries = 0
        self._empty_defer_key: tuple | None = None
        self._empty_defer_count = 0
        self._last_row_snapshot = None  # the last focus that was accepted, spoken or not
        self._transition_candidate_sig = None
        self._transition_candidate_since_ns: int | None = None
        self._transition_confirm_pending: bool = False
        self._records: deque[dict] = deque(maxlen=128)
        self._lost_records = 0
        self._hud_req_event = threading.Event()
        self._hud_done_event = threading.Event()
        self._hud_req_topic = 'all'
        self._last_hud_snapshot = None
        self._last_hud_ns: int | None = None
        self._hud_cache: dict[str, tuple[object, int]] = {}
        self._compass_streaming = False
        self._compass_callback = None
        self._compass_req_event = threading.Event()
        self._compass_done_event = threading.Event()
        self._last_compass_snapshot = None
        self._last_compass_ns: int | None = None
        self._hud_monitor_enabled = False
        self._hud_monitor_callback = None
        self._hud_monitor_interval_s = 1.25
        self._hud_monitor_topic = 'distance'
        self._sc_req_event = threading.Event()
        self._sc_done_event = threading.Event()
        self._sc_monitor_enabled = False
        self._sc_monitor_callback = None
        self._sc_monitor_interval_s = 1.0
        self._sc_last_log_index: int | None = None
        self._sc_reset_pending = False
        self._sc_read_seq = 0
        self._last_sc_snapshot = None
        self._last_sc_ns: int | None = None
        self._orbital_req_event = threading.Event()
        self._orbital_done_event = threading.Event()
        self._orbital_monitor_enabled = False
        self._orbital_monitor_callback = None
        self._orbital_monitor_interval_s = 0.14
        self._orbital_read_seq = 0
        self._last_orbital_snapshot = None
        self._last_orbital_ns: int | None = None
        self._last_native_status = None
        self._last_native_status_ns: int | None = None
        self._native_status_read_seq = 0
        self._last_outfitting_root = None
        self._last_outfitting_root_ns: int | None = None
        self._outfitting_root_read_seq = 0
        self._outfitting_header_announced = False
        self._last_outfitting_header_text: str | None = None
        self._ui_root_req_event = threading.Event()
        self._ui_root_done_event = threading.Event()
        self._ui_root_req_powerplay = False
        self._last_ui_root_snapshot = None
        self._last_ui_root_ns: int | None = None
        self._last_ui_root_class: str | None = None
        self._last_ui_root_is_full = False
        self._ui_root_read_seq = 0
        self._ui_root_last_error: str | None = None
        self._ship_state_req_event = threading.Event()
        self._ship_state_done_event = threading.Event()
        self._last_ship_state_snapshot = None
        self._last_ship_state_ns: int | None = None
        self._ship_state_read_seq = 0
        self._last_data_flow_snapshot = None
        self._last_data_flow_ns: int | None = None
        self._data_flow_read_seq = 0
        self._data_flow_events: deque = deque(maxlen=128)
        self._universe_req_event = threading.Event()
        self._universe_done_event = threading.Event()
        self._universe_req_force_macro = False
        self._last_universe_snapshot = None
        self._last_universe_ns: int | None = None
        self._universe_read_seq = 0
        self._universe_events: deque = deque(maxlen=128)
        self._last_full_orbital_snapshot = None
        self._last_full_orbital_ns: int | None = None
        self._docking_req_event = threading.Event()
        self._docking_done_event = threading.Event()
        self._fss_callback = None
        self._docking_monitor_enabled = False
        self._docking_monitor_callback = None
        self._docking_monitor_interval_s = 0.25
        self._docking_read_seq = 0
        self._last_docking_snapshot = None
        self._last_docking_ns: int | None = None
        self._combat_req_event = threading.Event()
        self._combat_done_event = threading.Event()
        self._combat_read_seq = 0
        self._last_combat_snapshot = None
        self._last_combat_ns: int | None = None
        self._survival_req_event = threading.Event()
        self._survival_done_event = threading.Event()
        self._survival_read_seq = 0
        self._last_survival_snapshot = None
        self._last_survival_ns: int | None = None
        self._cs_monitor_enabled = False
        self._cs_monitor_callback = None
        self._cs_monitor_interval_s = 0.9
        self._cs_monitor_read_combat = True
        self._collision_monitor_enabled = False
        self._collision_monitor_callback = None
        self._collision_monitor_interval_s = 0.28
        self._collision_read_seq = 0
        self._last_collision_snapshot = None
        self._last_collision_ns: int | None = None
        self._radar_monitor_enabled = False
        self._radar_monitor_callback = None
        self._radar_monitor_interval_s = 0.35
        self._radar_read_seq = 0
        self._last_radar_snapshot = None
        self._last_radar_ns: int | None = None
        self._onfoot_req_event = threading.Event()
        self._onfoot_done_event = threading.Event()
        self._onfoot_monitor_enabled = False
        self._onfoot_monitor_callback = None
        self._onfoot_monitor_interval_s = 0.24
        self._onfoot_turning_fast: bool = False
        self._onfoot_turning_fast_since: float = 0.0
        self._onfoot_elevator_active: bool = False
        self._onfoot_read_seq = 0
        self._last_humanoid_snapshot = None
        self._last_humanoid_ns: int | None = None
        self._last_humanoid_navmesh = None
        self._last_humanoid_navmesh_ns: int | None = None
        self._last_humanoid_physics_grid = None
        self._last_humanoid_physics_grid_ns: int | None = None
        self._galmap_req_event = threading.Event()
        self._galmap_done_event = threading.Event()
        self._galmap_monitor_enabled = False
        self._galmap_monitor_callback = None
        self._galmap_monitor_interval_s = 0.16
        self._galmap_read_seq = 0
        self._last_galmap_snapshot = None
        self._last_galmap_ns: int | None = None
        self._galmap_cam_req_event = threading.Event()
        self._galmap_cam_done_event = threading.Event()
        self._galmap_cam_read_seq = 0
        self._last_galmap_cam = None
        self._last_galmap_cam_ns: int | None = None
        self._focus_poll_seq: int = 0
        self._focus_refresh_requested: bool = False
        self._focus_refresh_done = threading.Event()
        self._focus_speech_suppressed: bool = False

    def bind_input_gate(self, gate) -> None:
        with self._lock:
            if type(gate) is not InputEpochGate or self._thread is not None or self._input_gate is not None:
                raise RuntimeError('ui_provider_input_gate_binding_invalid')
            self._input_gate = gate

    def set_verbosity(self, level: str) -> None:
        if level in ('quiet', 'normal', 'verbose'):
            with self._lock:
                self._verbosity = level

    @staticmethod
    def _snapshot_matches_gui_focus(snapshot, gui_focus: int | None) -> bool:
        if snapshot is None:
            return False
        kind = getattr(snapshot, 'screen_kind', None)
        snap_gf = getattr(snapshot, 'gui_focus', None)
        if gui_focus is None:
            return kind not in ('cockpit_panel', 'station_service', 'map_ui', 'codex') and snap_gf in (None, 0)
        if gui_focus in (1, 2, 3, 4):
            return kind == 'cockpit_panel' and snap_gf == gui_focus
        if gui_focus == 5:
            return kind == 'station_service' or (kind == 'generic_ui' and snap_gf == 5)
        if gui_focus in (6, 7, 8):
            return kind == 'map_ui'
        if gui_focus == 11:
            return kind == 'codex'
        return snap_gf == gui_focus

    def is_alive_healthy(self) -> bool:
        """Lightweight liveness + error-free check without allocating a full status dict."""
        with self._lock:
            thread = self._thread
            return bool(thread is not None and thread.is_alive() and self._error_type is None)

    def native_status_read_seq(self) -> int:
        with self._lock:
            return self._native_status_read_seq

    def _ui_root_usable_locked(self, snap_root_cls: str | None, now_ns: int) -> bool:
        if self._last_ui_root_snapshot is None or self._last_ui_root_ns is None:
            return False
        max_age_ns = (
            30_000_000_000
            if (snap_root_cls is not None and snap_root_cls == self._last_ui_root_class)
            else 3_000_000_000
        )
        return abs(now_ns - self._last_ui_root_ns) <= max_age_ns

    def set_gui_focus(self, gui_focus: int | None, *, paused_for_dashboard: bool = False) -> None:
        value = gui_focus if type(gui_focus) is int and 1 <= gui_focus <= 11 else None
        paused = bool(paused_for_dashboard)
        wake_only = False
        with self._lock:
            native_fresh = (
                self._last_native_status is not None
                and self._last_native_status_ns is not None
                and 0 <= (time.monotonic_ns() - self._last_native_status_ns) <= 1_500_000_000
            )
            effective_value = self._gui_focus if native_fresh else value
            gui_changed = (effective_value != self._gui_focus)
            paused_changed = (paused != self._paused_for_dashboard)
            if not gui_changed and not paused_changed:
                if native_fresh and value != self._gui_focus:
                    self._wake.set()
                    wake_only = True
                else:
                    return
            if not wake_only:
                self._gui_focus = effective_value
                self._paused_for_dashboard = paused
                if gui_changed:
                    self._gui_focus_epoch += 1
                    if effective_value != 5:
                        self._outfitting_header_announced = False
                        self._last_outfitting_header_text = None
                    if effective_value not in (6, 7, 8) and self._on_map_canvas:
                        self._on_map_canvas = False
                        self.publication_ready.set()
                self._absent_streak = 0
                if effective_value is not None or paused:
                    self._cockpit_ui_absent_confirmed = False
                if effective_value is not None and not self._paused_for_dashboard:
                    self._settle_retries = max(self._settle_retries, 6)
                if paused_changed or self._paused_for_dashboard:
                    self._clear_live_locked(keep_history=False)
                elif gui_changed:
                    # Status.json GuiFocus often lags Scaleform transitions by ~50-300ms.
                    # Preserve history (and any matching live message) when we already observed
                    # or announced the destination screen (e.g. Station Menu after Backspace
                    # from Starport Services) so the readout is never duplicated.
                    keep_history = self._snapshot_matches_gui_focus(self._prev_announced, effective_value)
                    if not self._snapshot_matches_gui_focus(self._current_snapshot, effective_value):
                        self._clear_live_locked(keep_history=keep_history)
                self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()

    def start(self, context: ProductContext, *, owned_handle, stop: threading.Event) -> None:
        with self._lock:
            if self._thread is not None:
                raise RuntimeError('ui_provider_is_single_use')
            if self._input_gate is not None and (
                self._input_gate.context is not context or self._input_gate.owned_handle is not owned_handle
            ):
                raise RuntimeError('ui_provider_input_gate_owner_changed')
            self._context, self._owned_handle, self._host_stop = context, owned_handle, stop
            self._reason = 'observing_ui'
            self._proof = ProviderStopProof(pending_jobs=1, detail='worker_still_running')
            self._thread = threading.Thread(target=self._run, name='elite-ui-provider', daemon=True)
            self._thread.start()

    def _host(self) -> None:
        if self._cancel.is_set() or (self._host_stop is not None and self._host_stop.is_set()):
            raise _ProviderStopped('ui_provider_stopped')
        try:
            proof = self._host_check(self._context, self._owned_handle)
            if type(proof) is not HostContextProof or proof.context is not self._context:
                raise _HostVerificationError('ui_provider_host_proof_invalid')
            proof.validate(self._context)
        except _HostVerificationError:
            raise
        except Exception as exc:
            if self._cancel.is_set() or (self._host_stop is not None and self._host_stop.is_set()):
                raise _ProviderStopped('ui_provider_stopped') from exc
            raise _HostVerificationError(str(exc)) from exc
        if self._owner_token is None:
            self._owner_token = proof.owner_token
        if self._owner_token != proof.owner_token:
            raise _HostVerificationError('ui_provider_host_owner_changed')

    def _record(self, kind: str, **payload) -> None:
        with self._lock:
            if len(self._records) == self._records.maxlen:
                self._lost_records += 1
            self._records.append({'kind': kind, **payload})

    def _clear_live_locked(self, *, keep_history: bool) -> None:
        self._pending = None
        self._current_message = None
        self._current_snapshot = None
        self._current_ui_root = None
        self._current_completed_ns = None
        self._current_stamp = None
        self._pre_start_announced = None
        self._transition_candidate_sig = None
        self._transition_candidate_since_ns = None
        self._transition_confirm_pending = False
        if not keep_history:
            self._announced_sig = None
            self._prev_announced = None
            self._prev_announced_ui_root = None
            self._last_started_message = None
            self._last_started_sig = None
            self._last_started_rollback = None
            self._last_started_mono = 0.0
            if self._in_text_input or self._on_map_canvas:
                self._in_text_input = False
                self._on_map_canvas = False
                self.publication_ready.set()

    def _has_active_ui_locked(self) -> bool:
        return (
            self._gui_focus is not None
            or self._prev_announced is not None
            or self._current_snapshot is not None
        )

    def has_active_ui_context(self) -> bool:
        """True while a Scaleform menu, dialog, station service, map, or cockpit panel is active."""
        with self._lock:
            return self._has_active_ui_locked()

    def has_live_ui_focus_for_cancel(self) -> bool:
        """True only while a live Scaleform menu, dialog, panel, map, or station UI has focus.

        Unlike ``has_active_ui_context()``, returns False once cockpit UI absence is confirmed
        so lingering ``_prev_announced`` history never causes flight keys to cancel speech.
        """
        lock = getattr(self, '_lock', None)
        if lock is None:
            return False
        with lock:
            if getattr(self, '_paused_for_dashboard', False):
                return False
            if getattr(self, '_gui_focus', None) is not None:
                return True
            if getattr(self, '_cockpit_ui_absent_confirmed', False):
                return False
            return (
                getattr(self, '_current_snapshot', None) is not None
                or getattr(self, '_prev_announced', None) is not None
            )

    def active_ui_root_class(self) -> str | None:
        """Return the live Scaleform UI root class currently open, or ``None`` when no UI is active."""
        lock = getattr(self, '_lock', None)
        if lock is None:
            return None
        with lock:
            if getattr(self, '_paused_for_dashboard', False) or getattr(self, '_cockpit_ui_absent_confirmed', False):
                return None
            snap = getattr(self, '_current_snapshot', None)
            cls = getattr(snap, 'root_class', None) if snap is not None else None
            return cls if isinstance(cls, str) and cls else None

    def in_text_input(self) -> bool:
        """True while Scaleform focus is inside an editable text-input control."""
        with self._lock:
            return self._in_text_input

    def on_map_canvas(self) -> bool:
        """True while Scaleform focus sits directly on the 3D MapUIApp canvas (not a panel button or input)."""
        lock = getattr(self, '_lock', None)
        if lock is None:
            return False
        with lock:
            return bool(getattr(self, '_on_map_canvas', False))

    def set_focus_speech_suppressed(self, suppressed: bool) -> None:
        """Suppress intermediate focus speech during closed-loop zone switching while keeping snapshots live."""
        wake = False
        with self._lock:
            prev = bool(getattr(self, '_focus_speech_suppressed', False))
            now = bool(suppressed)
            self._focus_speech_suppressed = now
            if prev and not now:
                wake = True
                self._wake.set()
        if wake and self._input_gate is not None:
            self._input_gate.wake_waiters()

    def _sync_input_locked(self) -> None:
        gate = self._input_gate
        if gate is None:
            return
        state = gate.status()
        press_epoch = gate.ui_press_epoch() if hasattr(gate, 'ui_press_epoch') else None
        onfoot_ui_hold_mode = bool(
            getattr(self, '_onfoot_monitor_enabled', False)
            and self._gui_focus is None
        )
        if (self._has_active_ui_locked() or not self._cockpit_ui_absent_confirmed or onfoot_ui_hold_mode) and press_epoch is not None:
            if press_epoch != self._ui_press_epoch_seen:
                self._ui_press_epoch_seen = press_epoch
                self._input_epoch_seen = state['epoch']
                self._settle_retries = 12 if state['foreground'] is True else 0
                if state['foreground'] is not True:
                    self._cockpit_ui_absent_confirmed = False
                self._clear_live_locked(keep_history=(state['foreground'] is True))
                self._reason = 'observed_input_pending'
            elif state['epoch'] != self._input_epoch_seen:
                self._input_epoch_seen = state['epoch']
                if state['foreground'] is True and not state['keys_held']:
                    self._settle_retries = max(self._settle_retries, 6)
            return
        if state['epoch'] != self._input_epoch_seen:
            self._input_epoch_seen = state['epoch']
            if press_epoch is not None:
                self._ui_press_epoch_seen = press_epoch
            self._settle_retries = 12 if state['foreground'] is True else 0
            if state['foreground'] is not True:
                self._cockpit_ui_absent_confirmed = False
            self._clear_live_locked(keep_history=(state['foreground'] is True))
            self._reason = 'observed_input_pending'

    def _input_allows_locked(self, stamp) -> bool:
        gate = self._input_gate
        if gate is None:
            return True
        if type(stamp) is _UIInputStamp:
            return gate.ui_current(stamp)
        return gate.current(stamp)

    def status(self) -> dict:
        with self._lock:
            self._sync_input_locked()
            available = (
                self._current_snapshot is not None
                and self._current_completed_ns is not None
                and 0 <= time.monotonic_ns() - self._current_completed_ns <= self.MAX_CURRENT_AGE_NS
                and self._input_allows_locked(self._current_stamp)
                and not self._cancel.is_set()
                and (self._host_stop is None or not self._host_stop.is_set())
            )
            return {
                'ready': True,
                'unified_ui_handler': True,
                'current_focus_available': available,
                'in_text_input': self._in_text_input,
                'reason': self._reason,
                'last_observed_reason': self._last_observed_reason,
                'focus_read_count': self._focus_read_count,
                'error_type': self._error_type,
                'text': pick(
                    '통합 Scaleform UI 핸들러가 메뉴와 조종석 패널을 안내합니다.',
                    'Unified Scaleform UI handler announces menus and cockpit panels.',
                ),
                'worker_alive': bool(self._thread and self._thread.is_alive()),
                'native_status_live': self._last_native_status is not None,
                'native_status_read_seq': self._native_status_read_seq,
                'native_status_last_error': self._native_status_last_error,
                'outfitting_root_active': self._last_outfitting_root is not None,
                'mission_board_root_active': bool(
                    self._last_ui_root_snapshot is not None
                    and getattr(self._last_ui_root_snapshot, 'mission_board', None) is not None
                ),
                'role_panel_root_active': bool(
                    self._last_ui_root_snapshot is not None
                    and getattr(self._last_ui_root_snapshot, 'role_panel', None) is not None
                ),
                'ui_root_contexts': (
                    list(self._last_ui_root_snapshot.active_contexts)
                    if self._last_ui_root_snapshot is not None
                    else []
                ),
                'ui_root_last_error': self._ui_root_last_error,
                'ship_state_live': self._last_ship_state_snapshot is not None,
                'ship_state_read_seq': self._ship_state_read_seq,
                'universe_live': self._last_universe_snapshot is not None,
                'universe_read_seq': self._universe_read_seq,
                'ship_heat_percent': (
                    round(self._last_ship_state_snapshot.best_heat_percent, 1)
                    if (self._last_ship_state_snapshot is not None
                        and self._last_ship_state_snapshot.best_heat_percent is not None)
                    else None
                ),
                'ship_speed_m_s': (
                    round(self._last_ship_state_snapshot.best_speed_m_s, 1)
                    if (self._last_ship_state_snapshot is not None
                        and self._last_ship_state_snapshot.best_speed_m_s is not None)
                    else None
                ),
                'ship_being_scanned': bool(
                    self._last_ship_state_snapshot is not None
                    and getattr(self._last_ship_state_snapshot, 'assist', None) is not None
                    and self._last_ship_state_snapshot.assist.is_being_scanned
                ),
                'cleanup': asdict(self._proof),
                'lost_records': self._lost_records,
            }

    def stop(self) -> ProviderStopProof:
        self._cancel.set()
        self._wake.set()
        self._hud_done_event.set()
        self._compass_done_event.set()
        self._sc_done_event.set()
        self._orbital_done_event.set()
        self._docking_done_event.set()
        self._combat_done_event.set()
        self._survival_done_event.set()
        self._ui_root_done_event.set()
        self._ship_state_done_event.set()
        self._galmap_done_event.set()
        self._galmap_cam_done_event.set()
        self._focus_refresh_done.set()
        self._universe_done_event.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()
        with self._lock:
            self._compass_streaming = False
            self._compass_callback = None
            self._hud_monitor_enabled = False
            self._hud_monitor_callback = None
            self._sc_monitor_enabled = False
            self._sc_monitor_callback = None
            self._orbital_monitor_enabled = False
            self._orbital_monitor_callback = None
            self._docking_monitor_enabled = False
            self._docking_monitor_callback = None
            self._fss_callback = None
            self._cs_monitor_enabled = False
            self._cs_monitor_callback = None
            self._collision_monitor_enabled = False
            self._collision_monitor_callback = None
            self._radar_monitor_enabled = False
            self._radar_monitor_callback = None
            self._galmap_monitor_enabled = False
            self._galmap_monitor_callback = None
            self._focus_speech_suppressed = False
            self._reason = 'stop_requested'
            self._clear_live_locked(keep_history=False)
            thread = self._thread
        if thread is not None:
            thread.join(0.5)
        with self._lock:
            if thread is not None and thread.is_alive():
                return ProviderStopProof(pending_jobs=1, detail='worker_still_running')
            reader = self._reader
            proof = self._proof
        if reader is not None and not proof.complete:
            try:
                proof = reader.close()
            except Exception as error:
                proof = ProviderStopProof(detail='ui_provider_close_' + type(error).__name__)
            with self._lock:
                if not self._proof.complete:
                    self._proof = proof
                    if proof.complete:
                        self._reader = None
                return self._proof
        return proof
