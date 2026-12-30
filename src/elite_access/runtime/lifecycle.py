"""ProductWorker lifecycle, ownership checks, state publishing, and settings helpers."""
from __future__ import annotations

import json
import queue
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .. import i18n, runtime_common as common
from ..celestial_safety import VALID_AUDIO_MODES, VALID_DETOUR_POLICIES, VALID_GUARD_MODES
from ..environment import read_bindings
from ..i18n import pick
from ..launcher_settings import LauncherSettings, VALID_AUDIO_VOLUMES, VALID_VERBOSITIES
from ..post_jump_avoidance import VALID_POST_JUMP_BEHAVIORS, normalize_post_jump_behavior
from ..product_provider import HostContextProof, ProviderStopProof
from ..process_control import _RunningOwnerResult, same_identity
from ..product_provider import ProductContext
from ..protocol import ProtocolError, SOURCES, _text, parse_timestamp, utc_now
from ..spatial_beacon import audio_volume_percent_to_gain, set_synthizer_master_gain
from ..speech_service import PrismBackend
from ..trace import TraceError
from ..ui import UIProvider
from ..windows import StopHotkey
from ..windows_input_observer import OWNER_EXITED, OWNER_STOPPING, _OwnerCheckFailure
from .constants import (
    PRODUCT_ACTIVE,
    PRODUCT_COMMANDS,
    PRODUCT_OWNER_EXIT_PENDING,
    PRODUCT_RECOVERY,
    PRODUCT_STOPPED,
)


def _prune_old_sessions(sessions_root: Path, *, current_session_id: str, keep_latest: int = 10) -> None:
    """Keep runtime/sessions bounded to recent sessions so traces never fill the disk."""
    if not sessions_root.is_dir():
        return
    try:
        entries = [
            p for p in sessions_root.iterdir()
            if p.is_dir() and p.name != current_session_id
        ]
        entries.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for old in entries[max(0, keep_latest - 1):]:
            shutil.rmtree(old, ignore_errors=True)
    except OSError:
        pass

def validate_product_command(command: dict, state: dict) -> None:
    if command.get('mode') != 'product' or command.get('kind') not in PRODUCT_COMMANDS:
        raise RuntimeError(pick(
            '제품 실행기는 연구 입력·관찰·수집·계측 요청을 받지 않습니다.',
            'Product runner does not accept research input, observation, capture, or instrumentation requests.',
        ))
    if command.get('session_id') != state['session_id']:
        raise RuntimeError(pick(
            '다른 제품 실행기의 명령입니다.',
            'Command belongs to a different product runner session.',
        ))
    if (type(command.get('generation')) is not int
            or command['generation'] != state.get('generation')):
        raise RuntimeError(pick(
            '이전 제품 관측 세대의 명령입니다.',
            'Command belongs to an older product observation generation.',
        ))
    created = datetime.fromisoformat(command['created_at'])
    if created.tzinfo is None or not 0 <= (datetime.now(timezone.utc) - created).total_seconds() <= 10:
        raise RuntimeError(pick(
            '제품 명령의 요청 시각이 유효하지 않습니다.',
            'Product command timestamp is not valid.',
        ))
    kind, phase = command['kind'], state['phase']
    if kind == 'resume' and phase != PRODUCT_STOPPED:
        raise RuntimeError(pick(
            '안전하게 중지된 제품 실행기만 다시 시작할 수 있습니다.',
            'Only a cleanly stopped product runner can be resumed.',
        ))
    if kind == 'announce' and (phase != PRODUCT_ACTIVE or command.get('command') not in {'help', 'repeat', 'verbosity'}):
        raise RuntimeError(pick(
            '현재 제품 상태에서 사용할 수 없는 안내 명령입니다.',
            'Announcement command is not available in the current product state.',
        ))


class LifecycleMixin:
    def acquisition_host_check(self, context, owned_handle):
        """Read the original host capability; never reacquire from a PID/file."""
        if (context is not self.context or owned_handle is not self.owned_handle
                or owned_handle is None or self.stop.is_set() or self._input_exit_transition() is not None
                or self.state.get('game_owned') is not True or not self.acquisition_owner_token):
            raise RuntimeError('menu_acquisition_host_context_changed')
        token = self.acquisition_owner_token
        identity = {'pid': context.pid, 'creation': context.creation, 'path': context.executable}
        proof = owned_handle.probe()
        if (proof.get('status') != 'running' or proof.get('running') is not True
                or proof.get('handle_verified') is not True
                or not same_identity(proof.get('identity'), identity)
                or not same_identity(self.state['game'], identity) or not owned_handle.matches(identity)
                or common.executable_signature(Path(context.executable)) != self.signature
                or context is not self.context or owned_handle is not self.owned_handle
                or token != self.acquisition_owner_token or self.stop.is_set()
                or self._input_exit_transition() is not None):
            raise RuntimeError('menu_acquisition_retained_game_unverified')
        return HostContextProof(context, token, running=True, owned_handle_retained=True)

    def input_owner_check(self, context, owned_handle):
        verdict = self._input_owner_verdict(context, owned_handle)
        return False if type(verdict) in (_OwnerCheckFailure, _RunningOwnerResult) else verdict

    def _input_owner_exit_verdict(self, context, owned_handle):
        return self._input_owner_verdict(context, owned_handle, _pending_exit_only=True)

    def _input_owner_verdict(self, context, owned_handle, *, _pending_exit_only=False):
        # Owner thread only. No new PID handle or file hash on callback path.
        def bound():
            return (context is self.context and owned_handle is self.owned_handle
                    and owned_handle is not None and type(context) is ProductContext
                    and self.state.get('game_owned') is True
                    and type(context.generation) is int and type(context.session_id) is str
                    and type(self.state.get('generation')) is int
                    and context.generation == self.state['generation']
                    and context.session_id == self.state.get('session_id'))

        if (not bound() or type(context.pid) is not int or type(context.creation) is not int
                or type(context.executable) is not str):
            return _OwnerCheckFailure.CYCLE_CHANGED
        identity = {'pid': context.pid, 'creation': context.creation, 'path': context.executable}

        def typed_same(value):
            return (type(value) is dict and type(value.get('pid')) is int
                    and type(value.get('creation')) is int and type(value.get('path')) is str
                    and same_identity(value, identity))

        if not typed_same(self.state.get('game')):
            return _OwnerCheckFailure.GAME_IDENTITY_MISMATCH
        if self.stop.is_set():
            return OWNER_STOPPING
        if _pending_exit_only:
            result = owned_handle._check_running_input_owner(identity, _pending_exit_only=True)
            if not bound():
                return _OwnerCheckFailure.CYCLE_CHANGED
            if not typed_same(self.state.get('game')):
                return _OwnerCheckFailure.GAME_IDENTITY_MISMATCH
            return OWNER_STOPPING if self.stop.is_set() else result
        proof = owned_handle.probe()
        if type(proof) is not dict:
            return _OwnerCheckFailure.PROBE_UNVERIFIED
        if not typed_same(proof.get('identity')):
            return _OwnerCheckFailure.PROBE_IDENTITY_MISMATCH
        if proof.get('handle_verified') is not True or proof.get('status') not in ('running', 'exited'):
            error = proof.get('error')
            if type(error) is str:
                return {'owned_handle_closed': _OwnerCheckFailure.PROBE_HANDLE_CLOSED,
                        'process_wait_failed': _OwnerCheckFailure.PROBE_WAIT_FAILED,
                        'exit_code_unavailable': _OwnerCheckFailure.PROBE_EXIT_CODE_UNAVAILABLE,
                        }.get(error, _OwnerCheckFailure.PROBE_UNVERIFIED)
            return _OwnerCheckFailure.PROBE_UNVERIFIED
        exited = proof['status'] == 'exited'
        if exited:
            code = proof.get('exit_code')
            if (proof.get('running') is not False or proof.get('signaled') is not True
                    or type(code) is not int or not 0 <= code <= 0xffffffff):
                return _OwnerCheckFailure.PROBE_UNVERIFIED
            if owned_handle.matches(identity, _exited_with_code=code) is not True:
                return _OwnerCheckFailure.EXIT_RECHECK_UNVERIFIED
        else:
            if proof.get('running') is not True:
                return _OwnerCheckFailure.PROBE_UNVERIFIED
            match = owned_handle._check_running_input_owner(identity)
            if match is not True:
                if type(match) is not _RunningOwnerResult:
                    return _OwnerCheckFailure.RUNNING_IDENTITY_UNVERIFIED
                if not match.exit_verified:
                    if match.exit_pending:
                        if not bound():
                            return _OwnerCheckFailure.CYCLE_CHANGED
                        if not typed_same(self.state.get('game')):
                            return _OwnerCheckFailure.GAME_IDENTITY_MISMATCH
                        if self.stop.is_set():
                            return OWNER_STOPPING
                    return match
                exited = True
        if not bound():
            return _OwnerCheckFailure.CYCLE_CHANGED
        if not typed_same(self.state.get('game')):
            return _OwnerCheckFailure.GAME_IDENTITY_MISMATCH
        if self.stop.is_set():
            return OWNER_STOPPING
        return OWNER_EXITED if exited else True

    def _material_state_key(self) -> tuple:
        s = self.state
        menus = s.get('menus')
        obs = s.get('input_observer')
        dash = s.get('dashboard_gate')
        raw_menu_reason = menus.get('reason') if isinstance(menus, dict) else None
        if raw_menu_reason == 'observed_input_pending' or (
            isinstance(raw_menu_reason, str) and raw_menu_reason.startswith('ui_focus:')
        ):
            # Collapse normal per-keypress UI focus transitions so atomic_json()
            # does not fsync active.json/state.json on every arrow press.
            menu_reason_key = 'ui_focus_active'
        else:
            menu_reason_key = raw_menu_reason
        return (
            s.get('phase'),
            s.get('generation'),
            s.get('product_running'),
            s.get('accepting_commands'),
            s.get('game_owned'),
            s.get('owned_game_handle_retained'),
            s.get('game_still_running'),
            s.get('nvda'),
            s.get('last_error'),
            s.get('cleanup_state'),
            s.get('stop_reason'),
            menu_reason_key,
            menus.get('error_type') if isinstance(menus, dict) else None,
            obs.get('error') if isinstance(obs, dict) else None,
            obs.get('foreground') if isinstance(obs, dict) else None,
            dash.get('open') if isinstance(dash, dict) else None,
        )

    def _set_owner_live_cache(self, status: str) -> None:
        snapshot = (status, self.state.get('generation', 0), time.monotonic(), self.state.get('game'))
        lock = getattr(self, '_owner_live_lock', None)
        if lock is not None:
            with lock:
                self._owner_live_snapshot = snapshot
        else:
            self._owner_live_snapshot = snapshot

    def _is_owner_live_for_worker(self) -> bool:
        if (self.stop.is_set() or not self.state.get('product_running')
                or self.owned_handle is None or self._input_exit_transition() is not None):
            return False
        lock = getattr(self, '_owner_live_lock', None)
        if lock is not None:
            with lock:
                snapshot = getattr(self, '_owner_live_snapshot', None)
        else:
            snapshot = getattr(self, '_owner_live_snapshot', None)
        if snapshot is None:
            return False
        status, gen, updated_mono, game = snapshot
        if status != 'running' or gen != self.state.get('generation'):
            return False
        if (time.monotonic() - updated_mono) > 0.5:
            return False
        return same_identity(game, self.state.get('game'))

    @staticmethod
    def _drain_queue(q: queue.SimpleQueue) -> None:
        while not q.empty():
            try:
                q.get_nowait()
            except Exception:
                break

    def _refresh_owner_after_blocking_call(self) -> bool:
        if self.owned_handle is None:
            return True
        if self.stop.is_set() or not self.state.get('product_running'):
            return False
        try:
            return self.retained_game().get('status') == 'running'
        except Exception:
            return False

    def publish(self, phase: str | None = None, *, required=True) -> bool:
        if phase:
            self.state['phase'] = phase
        self.state['accepting_commands'] = self.state['phase'] in {PRODUCT_ACTIVE, PRODUCT_STOPPED, PRODUCT_RECOVERY}
        self.state['updated_at'] = common.now()
        first_error = None
        for path in (self.project / 'runtime' / 'active.json', self.session / 'state.json'):
            try:
                common.atomic_json(path, self.state)
            except OSError as error:
                first_error = first_error or error
                self.state['state_write_error'] = str(error)
        if first_error is None:
            self._last_publish_mono = time.monotonic()
            self._last_publish_material = self._material_state_key()
            self._publish_retry_after_mono = 0.0
        elif required:
            raise first_error
        callback = getattr(self, '_on_state_change', None)
        if callable(callback):
            try:
                callback(dict(self.state))
            except Exception:
                pass
        return first_error is None

    def _wake_provider(self) -> None:
        ev = getattr(self.provider, 'publication_ready', None)
        if ev is not None:
            try:
                ev.set()
            except Exception:
                pass

    def request_stop(self) -> None:
        """Thread-safe stop request for in-process hosts (e.g. GUI launcher)."""
        self.stop.set()
        self._wake_provider()

    def apply_settings(self, settings: LauncherSettings | dict) -> None:
        normalized = (
            settings if isinstance(settings, LauncherSettings)
            else LauncherSettings.from_mapping(settings if isinstance(settings, dict) else None)
        )
        self._language = normalized.language
        i18n.set_language(normalized.language)
        self._pending_settings_ops.put(('settings', normalized))
        self._wake_provider()

    def set_verbosity(self, level: str) -> None:
        if level in VALID_VERBOSITIES:
            self._pending_settings_ops.put(('verbosity', level))
            self._wake_provider()

    def set_horizon_beacon_enabled(self, enabled: bool) -> None:
        self._pending_settings_ops.put(('horizon_beacon', bool(enabled)))
        self._wake_provider()

    def set_mining_sonar_enabled(self, enabled: bool) -> None:
        self._pending_settings_ops.put(('mining_sonar', bool(enabled)))
        self._wake_provider()

    def set_audio_volume_percent(self, percent: int) -> None:
        if type(percent) is int and percent in VALID_AUDIO_VOLUMES:
            self._pending_settings_ops.put(('audio_volume', percent))
            self._wake_provider()

    def set_post_jump_avoidance_enabled(self, enabled: bool) -> None:
        self._pending_settings_ops.put(('post_jump_avoidance', bool(enabled)))
        self._wake_provider()

    def set_proximity_audio_enabled(self, enabled: bool) -> None:
        self._pending_settings_ops.put(('proximity_audio', bool(enabled)))
        self._wake_provider()

    def set_celestial_guard_mode(self, mode: str) -> None:
        if isinstance(mode, str) and mode in VALID_GUARD_MODES:
            self._pending_settings_ops.put(('celestial_guard_mode', mode))
            self._wake_provider()

    def set_post_jump_behavior(self, behavior: str) -> None:
        if isinstance(behavior, str) and behavior in VALID_POST_JUMP_BEHAVIORS:
            self._pending_settings_ops.put(('post_jump_behavior', behavior))
            self._wake_provider()

    def set_beacon_detour_policy(self, policy: str) -> None:
        if isinstance(policy, str) and policy in VALID_DETOUR_POLICIES:
            self._pending_settings_ops.put(('beacon_detour_policy', policy))
            self._wake_provider()

    def set_celestial_audio_mode(self, mode: str) -> None:
        if isinstance(mode, str) and mode in VALID_AUDIO_MODES:
            self._pending_settings_ops.put(('celestial_audio_mode', mode))
            self._wake_provider()

    def set_eddn_enabled(self, enabled: bool) -> None:
        self._pending_settings_ops.put(('eddn', bool(enabled)))
        self._wake_provider()

    def reload_bindings(self) -> None:
        self._pending_settings_ops.put(('reload_bindings', None))
        self._wake_provider()

    def _drain_pending_settings(self) -> None:
        changed = False
        while True:
            try:
                kind, value = self._pending_settings_ops.get_nowait()
            except queue.Empty:
                break
            if kind == 'settings' and isinstance(value, LauncherSettings):
                self._language = value.language
                i18n.set_language(value.language)
                self._initial_verbosity = value.verbosity
                if self.controller is not None:
                    self.controller.verbosity = value.verbosity
                provider = getattr(self, 'provider', None)
                if callable(getattr(provider, 'set_verbosity', None)):
                    provider.set_verbosity(value.verbosity)
                self._horizon_beacon_enabled = bool(value.horizon_beacon_enabled)
                if self.horizon_beacon is not None:
                    self.horizon_beacon.set_enabled(self._horizon_beacon_enabled)
                self._mining_sonar_enabled = bool(value.mining_sonar_enabled)
                if getattr(self, 'mining_sonar', None) is not None:
                    self.mining_sonar.set_enabled(self._mining_sonar_enabled)
                self._audio_volume_percent = value.audio_volume_percent
                set_synthizer_master_gain(audio_volume_percent_to_gain(self._audio_volume_percent))
                raw_guard = getattr(value, 'celestial_guard_mode', 'balanced')
                self._celestial_guard_mode = raw_guard if raw_guard in VALID_GUARD_MODES else 'balanced'
                raw_detour = getattr(value, 'beacon_detour_policy', 'auto')
                self._beacon_detour_policy = raw_detour if raw_detour in VALID_DETOUR_POLICIES else 'auto'
                raw_cam = getattr(value, 'celestial_audio_mode', None)
                self._celestial_audio_mode = (
                    raw_cam if raw_cam in VALID_AUDIO_MODES
                    else ('auto' if bool(value.proximity_audio_enabled) else 'off')
                )
                self._proximity_audio_enabled = (
                    bool(value.proximity_audio_enabled) and self._celestial_audio_mode != 'off'
                )
                if self.proximity_beacon is not None:
                    self.proximity_beacon.set_enabled(self._proximity_audio_enabled)
                    if hasattr(self.proximity_beacon, 'set_celestial_audio_mode'):
                        self.proximity_beacon.set_celestial_audio_mode(self._celestial_audio_mode)
                collider_snd = getattr(self, 'collider_soundscape', None)
                if collider_snd is not None:
                    collider_snd.set_enabled(self._proximity_audio_enabled)
                self._post_jump_behavior = normalize_post_jump_behavior(
                    getattr(value, 'post_jump_behavior', None),
                    enabled=bool(value.post_jump_avoidance_enabled),
                    seamless_dethrottle_only=bool(value.seamless_post_jump_beacon),
                )
                self._post_jump_avoidance_enabled = (self._post_jump_behavior != 'off')
                self._seamless_post_jump_beacon = (self._post_jump_behavior == 'dethrottle_only')
                if self.post_jump_avoidance is not None:
                    if hasattr(self.post_jump_avoidance, 'set_behavior'):
                        self.post_jump_avoidance.set_behavior(self._post_jump_behavior)
                    else:
                        self.post_jump_avoidance.set_enabled(self._post_jump_avoidance_enabled)
                        self.post_jump_avoidance.set_seamless_dethrottle_only(self._seamless_post_jump_beacon)
                if getattr(self.controller, '_ship_feedback', None) is not None:
                    self.controller._ship_feedback.post_jump_avoidance_enabled = self._post_jump_avoidance_enabled
                    self.controller._ship_feedback.seamless_post_jump_beacon = self._seamless_post_jump_beacon
                self._eddn_enabled = bool(value.eddn_enabled)
                eddn = getattr(self, 'eddn_contributor', None)
                if eddn is not None:
                    eddn.set_enabled(self._eddn_enabled)
                    self.state['eddn'] = eddn.status()
                changed = True
            elif kind == 'verbosity' and value in VALID_VERBOSITIES:
                self._initial_verbosity = value
                if self.controller is not None:
                    self.controller.verbosity = value
                provider = getattr(self, 'provider', None)
                if callable(getattr(provider, 'set_verbosity', None)):
                    provider.set_verbosity(value)
                changed = True
            elif kind == 'horizon_beacon':
                self._horizon_beacon_enabled = bool(value)
                if self.horizon_beacon is not None:
                    self.horizon_beacon.set_enabled(self._horizon_beacon_enabled)
                changed = True
            elif kind == 'mining_sonar':
                self._mining_sonar_enabled = bool(value)
                if getattr(self, 'mining_sonar', None) is not None:
                    self.mining_sonar.set_enabled(self._mining_sonar_enabled)
                changed = True
            elif kind == 'audio_volume' and type(value) is int and value in VALID_AUDIO_VOLUMES:
                self._audio_volume_percent = value
                set_synthizer_master_gain(audio_volume_percent_to_gain(value))
                changed = True
            elif kind == 'post_jump_avoidance':
                self._post_jump_avoidance_enabled = bool(value)
                seamless = bool(getattr(self, '_seamless_post_jump_beacon', True))
                self._post_jump_behavior = (
                    ('dethrottle_only' if seamless else 'dethrottle_and_turn')
                    if self._post_jump_avoidance_enabled
                    else 'off'
                )
                if self.post_jump_avoidance is not None:
                    if hasattr(self.post_jump_avoidance, 'set_behavior'):
                        self.post_jump_avoidance.set_behavior(self._post_jump_behavior)
                    else:
                        self.post_jump_avoidance.set_enabled(self._post_jump_avoidance_enabled)
                if getattr(self.controller, '_ship_feedback', None) is not None:
                    self.controller._ship_feedback.post_jump_avoidance_enabled = self._post_jump_avoidance_enabled
                changed = True
            elif kind == 'post_jump_behavior' and value in VALID_POST_JUMP_BEHAVIORS:
                self._post_jump_behavior = value
                self._post_jump_avoidance_enabled = (value != 'off')
                self._seamless_post_jump_beacon = (value == 'dethrottle_only')
                if self.post_jump_avoidance is not None:
                    if hasattr(self.post_jump_avoidance, 'set_behavior'):
                        self.post_jump_avoidance.set_behavior(value)
                    else:
                        self.post_jump_avoidance.set_enabled(self._post_jump_avoidance_enabled)
                        self.post_jump_avoidance.set_seamless_dethrottle_only(self._seamless_post_jump_beacon)
                if getattr(self.controller, '_ship_feedback', None) is not None:
                    self.controller._ship_feedback.post_jump_avoidance_enabled = self._post_jump_avoidance_enabled
                    self.controller._ship_feedback.seamless_post_jump_beacon = self._seamless_post_jump_beacon
                changed = True
            elif kind == 'celestial_guard_mode' and value in VALID_GUARD_MODES:
                self._celestial_guard_mode = value
                changed = True
            elif kind == 'beacon_detour_policy' and value in VALID_DETOUR_POLICIES:
                self._beacon_detour_policy = value
                changed = True
            elif kind == 'celestial_audio_mode' and value in VALID_AUDIO_MODES:
                self._celestial_audio_mode = value
                self._proximity_audio_enabled = (value != 'off')
                if self.proximity_beacon is not None:
                    self.proximity_beacon.set_enabled(self._proximity_audio_enabled)
                    if hasattr(self.proximity_beacon, 'set_celestial_audio_mode'):
                        self.proximity_beacon.set_celestial_audio_mode(value)
                collider_snd = getattr(self, 'collider_soundscape', None)
                if collider_snd is not None:
                    collider_snd.set_enabled(self._proximity_audio_enabled)
                changed = True
            elif kind == 'proximity_audio':
                self._proximity_audio_enabled = bool(value)
                if not self._proximity_audio_enabled:
                    self._celestial_audio_mode = 'off'
                elif getattr(self, '_celestial_audio_mode', 'off') == 'off':
                    self._celestial_audio_mode = 'auto'
                if self.proximity_beacon is not None:
                    self.proximity_beacon.set_enabled(self._proximity_audio_enabled)
                    if hasattr(self.proximity_beacon, 'set_celestial_audio_mode'):
                        self.proximity_beacon.set_celestial_audio_mode(self._celestial_audio_mode)
                collider_snd = getattr(self, 'collider_soundscape', None)
                if collider_snd is not None:
                    collider_snd.set_enabled(self._proximity_audio_enabled)
                changed = True
            elif kind == 'eddn':
                self._eddn_enabled = bool(value)
                eddn = getattr(self, 'eddn_contributor', None)
                if eddn is not None:
                    eddn.set_enabled(self._eddn_enabled)
                    self.state['eddn'] = eddn.status()
                changed = True
            elif kind == 'reload_bindings':
                if self.install is not None and self.install.get('install_root'):
                    try:
                        self.bindings = read_bindings(install_root=Path(self.install['install_root']))
                        self._toggle_binding_cache.clear()
                        if self.dashboard is not None:
                            self.dashboard.set_bindings(self.bindings)
                        if self.post_jump_avoidance is not None:
                            self.post_jump_avoidance.set_bindings(self.bindings)
                        if self.compass_align is not None and hasattr(self.compass_align, 'set_bindings'):
                            self.compass_align.set_bindings(self.bindings)
                        of_align = getattr(self, 'onfoot_align', None)
                        if of_align is not None and hasattr(of_align, 'set_bindings'):
                            of_align.set_bindings(self.bindings)
                        from ..onfoot_align_assist import resolve_onfoot_turn_vk_map, resolve_onfoot_walk_vks
                        if self.dashboard_gate is not None and callable(getattr(self.dashboard_gate, 'configure_onfoot_turn_damper', None)):
                            self.dashboard_gate.configure_onfoot_turn_damper(
                                vk_to_axis=resolve_onfoot_turn_vk_map(self.bindings),
                            )
                        obs = getattr(self, 'input_observer', None)
                        if obs is not None and callable(getattr(obs.gate, 'set_onfoot_walk_vks', None)):
                            obs.gate.set_onfoot_walk_vks(resolve_onfoot_walk_vks(self.bindings))
                    except OSError:
                        pass
                changed = True
        if changed:
            self._last_dashboard_sync_key = None

    def _in_memory_record(self, source, kind, payload, *, observed_at=None):
        raw_build_id = getattr(self.store, 'build_id', None)
        raw_session_id = getattr(self.store, 'session_id', None)
        build_id = (raw_build_id if isinstance(raw_build_id, str) and raw_build_id.strip()
                    else self.state.get('build_id') or 'unknown')
        session_id = (raw_session_id if isinstance(raw_session_id, str) and raw_session_id.strip()
                      else self.state.get('session_id') or 'unknown')
        ts = observed_at or utc_now()
        _text(build_id, 'build_id', limit=256)
        _text(session_id, 'session_id', limit=256)
        _text(kind, 'kind', limit=128)
        if observed_at:
            parse_timestamp(ts)
        if not isinstance(source, str) or source not in SOURCES:
            raise ProtocolError('unknown observation source')
        if not isinstance(payload, dict):
            raise ProtocolError('payload must be an object')
        try:
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            frozen_payload = json.loads(encoded)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ProtocolError('payload must contain finite JSON values') from exc
        if frozen_payload != payload:
            raise ProtocolError('payload must use JSON object keys and values')
        events_count = self.state.get('events', 0)
        store_seq = getattr(self.store, '_seq', 0)
        prev_seq = max(
            getattr(self, '_last_record_seq', 0),
            events_count if type(events_count) is int else 0,
            store_seq if type(store_seq) is int else 0,
        )
        seq = prev_seq + 1
        self._last_record_seq = seq
        return {
            'schema': 1,
            'build_id': build_id,
            'session_id': session_id,
            'seq': seq,
            'observed_at': ts,
            'source': source,
            'kind': kind,
            'payload': frozen_payload,
        }

    def record(self, source, kind, payload, *, observed_at=None):
        if self.store is None:
            return None
        if getattr(self, '_trace_degraded', False):
            return self._in_memory_record(source, kind, payload, observed_at=observed_at)
        try:
            event = self.store.append(source, kind, payload, observed_at=observed_at)
        except (TraceError, OSError, sqlite3.Error) as error:
            self._trace_degraded = True
            self.state['trace_degraded'] = True
            self.state['trace_error'] = type(error).__name__
            return self._in_memory_record(source, kind, payload, observed_at=observed_at)
        if isinstance(event, dict) and type(event.get('seq')) is int:
            self._last_record_seq = max(getattr(self, '_last_record_seq', 0), event['seq'])
        self.state['events'] += 1
        return event

    def notice(self, text: str, *, interrupt=False):
        result = {'text': text, 'product_semantics': False, 'user_heard': None}
        if self.transport is not None:
            for channel in ('speech', 'braille'):
                try:
                    result[channel + '_result'] = (self.transport.speak(text, interrupt=interrupt)
                                                  if channel == 'speech' else self.transport.braille(text))
                except Exception as error:
                    result[channel + '_error_type'] = type(error).__name__
                    self.state['nvda'] = 'delivery_failed'
        try:
            self.record('system', 'product_notice', result)
        except Exception as error:
            self.state['trace_error'] = type(error).__name__

    @staticmethod
    def _is_managed_ui_provider(provider) -> bool:
        return isinstance(provider, UIProvider)

    def prepare_output(self):
        if self.transport is None:
            transport = PrismBackend()
            available = transport.available()
            self.state['nvda'] = 'available' if available else 'unavailable'
            self.state['speech_backend'] = transport.name
            self.transport = transport if available else None
        if self.hotkeys is None and not self.stop.is_set():
            self.hotkeys = StopHotkey(self.stop, self.hotkey_commands)
            self.hotkeys.__enter__()

    def watch_stop(self):
        while not self.watcher_done.wait(self.STOP_WATCH_INTERVAL_S):
            try:
                command = common.read_json(self.session / 'stop.json')
                if not isinstance(command, dict):
                    continue
                # Generation changes before clearing the event on resume. A
                # prior stop marker can never stop a later observation cycle.
                with self.stop_transition:
                    if (command.get('kind') == 'stop' and command.get('mode') == 'product'
                            and command.get('session_id') == self.state['session_id']
                            and command.get('generation') == self.state['generation']):
                        self.stop.set()
            except (OSError, ValueError):
                pass

    def _input_exit_transition(self):
        return getattr(getattr(self, 'input_observer', None), 'owner_exit_transition', None)

    def _publish_input_exit_pending(self):
        self._set_owner_live_cache('owner_exit_pending')
        self.state['input_observer'] = self.input_observer.status()
        self.state.pop('game_exit', None)
        self.state['game_still_running'] = None
        if self.state['phase'] != PRODUCT_OWNER_EXIT_PENDING:
            self.publish(PRODUCT_OWNER_EXIT_PENDING, required=False)
        self.refresh_speech()
