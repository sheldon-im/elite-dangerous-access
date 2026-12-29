"""Headless controller orchestrating the window-only accessibility launcher.

Separates all game-detection, live read-only attach/detach, worker lifecycle,
settings persistence, keyboard preset management, and Steam launch logic from
the wxPython view so every behavior is deterministic and unit-testable.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any, Callable

from . import i18n, runtime_manager
from .desktop import Desktop, DesktopCancelled
from .environment import discover_install
from .keyboard_preset import apply_keyboard_preset, keyboard_preset_status, restore_keyboard_preset
from .launcher_settings import LauncherSettings, load_launcher_settings, save_launcher_settings
from .launcher_uia_proxy import classify_install_source, format_open_launcher_log, launching_phase_label
from .launcher_sync_helpers import (
    PHASE_LABELS_KR,
    VERBOSITY_LABELS_KR,
    apply_runner_telemetry_locked,
    audio_volume_label,
    build_product_worker_config,
    classify_worker_exit,
    cleanup_aborted_worker,
    format_last_error,
    format_nvda_status,
    format_settings_saved_log,
    format_worker_attach_log,
    format_worker_exit_log,
    language_label,
    load_settings_if_changed,
    map_external_runner_phase,
    merge_launcher_settings,
    phase_label,
    read_external_product_runner_state,
    read_settings_file_sha256,
    render_launcher_status_text,
    shortcut_help_text,
    verbosity_label,
)
from .runtime import PRODUCT_ACTIVE, PRODUCT_RECOVERY, ProductWorker
from .spatial_beacon import audio_volume_percent_to_gain, set_synthizer_master_gain
from .speech_service import PrismBackend
from .windows import processes


KST = timezone(timedelta(hours=9))
_UNSET = object()


def __getattr__(name: str) -> Any:
    if name == 'SHORTCUT_HELP_TEXT':
        return shortcut_help_text()
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


@dataclass(frozen=True)
class LauncherSnapshot:
    phase: str
    phase_label: str
    game_detected: bool
    game_pid: int | None
    attach_mode: str | None
    build_id: str | None
    nvda_status: str
    preset_active: bool
    preset_ship_name: str | None
    settings: LauncherSettings
    last_error: str | None
    status_text: str
    log_lines: tuple[str, ...]
    active_or_waiting: bool
    install_source: str = 'unknown'


def _default_worker_factory(config: dict, *, on_state_change=None):
    return ProductWorker(config, on_state_change=on_state_change)


class LauncherController:
    """Thread-safe controller backing the window-only wxPython launcher."""

    POLL_WAIT_SECONDS = 0.8

    def __init__(
        self,
        project: Path,
        *,
        install_root: str | None = None,
        on_update: Callable[[LauncherSnapshot], None] | None = None,
        worker_factory=_default_worker_factory,
        process_finder: Callable[[str], list[dict]] = processes,
        speech_factory: Callable[[], Any] = PrismBackend,
        preset_status_fn=keyboard_preset_status,
        preset_apply_fn=apply_keyboard_preset,
        preset_restore_fn=restore_keyboard_preset,
        discover_install_fn=discover_install,
        desktop_factory=Desktop,
    ) -> None:
        self.project = Path(project).resolve()
        self._lock = threading.RLock()
        self._launcher_uia_lock = threading.Lock()
        self._on_update = on_update
        self._worker_factory = worker_factory
        self._process_finder = process_finder
        self._speech_factory = speech_factory
        self._preset_status_fn = preset_status_fn
        self._preset_apply_fn = preset_apply_fn
        self._preset_restore_fn = preset_restore_fn
        self._discover_install_fn = discover_install_fn
        self._desktop_factory = desktop_factory

        self._cli_install_root = install_root.strip() if isinstance(install_root, str) and install_root.strip() else None
        self._settings = load_launcher_settings(self.project)
        self._settings_revision: int = 0
        self._settings_file_sha256: str | None = self._read_settings_file_sha256()
        if self._cli_install_root and self._cli_install_root != self._settings.install_root:
            self._settings = replace(self._settings, install_root=self._cli_install_root)
        i18n.set_language(self._settings.language)
        set_synthizer_master_gain(audio_volume_percent_to_gain(self._settings.audio_volume_percent))

        self._phase = 'idle'
        self._game_detected = False
        self._game_pid: int | None = None
        self._attach_mode: str | None = None
        self._build_id: str | None = None
        self._nvda_state = 'unchecked'
        self._nvda_detail: str | None = None
        self._preset_active = False
        self._preset_ship_name: str | None = None
        self._last_error_code: str | None = None
        self._last_error_detail: str | None = None
        self._install_source: str = 'unknown'
        self._logs: deque[str] = deque(maxlen=80)

        self._desired_active = False
        self._reconnect_requested = False
        self._external_runner_logged: tuple[int | None, str | None] | None = None
        self._closing = threading.Event()
        self._wake = threading.Event()
        self._launch_stop = threading.Event()
        self._worker: Any = None
        self._supervisor: threading.Thread | None = None
        self._launch_thread: threading.Thread | None = None

        self._refresh_environment_probe(notify=False)
        self._append_log(
            i18n.pick(
                '실행기를 준비했습니다. 게임을 끄지 않고 언제든 연결하거나 해제할 수 있습니다.',
                'Launcher is ready. You can attach or detach anytime without closing the game.',
            ),
            notify=False,
        )

    def _clear_error_locked(self) -> None:
        self._last_error_code = None
        self._last_error_detail = None

    def _set_error_locked(self, code: str, detail: str | None = None) -> None:
        self._last_error_code = code
        self._last_error_detail = detail

    def _format_last_error_locked(self) -> str | None:
        return format_last_error(self._last_error_code, self._last_error_detail)

    def _format_nvda_status_locked(self) -> str:
        return format_nvda_status(self._nvda_state, self._nvda_detail)

    def set_on_update(self, callback: Callable[[LauncherSnapshot], None] | None) -> None:
        with self._lock:
            self._on_update = callback

    def _emit_update(self) -> None:
        snap = self.snapshot()
        with self._lock:
            cb = self._on_update
        if callable(cb):
            try:
                cb(snap)
            except Exception:
                pass

    def _append_log(self, message: str, *, notify: bool = True) -> None:
        stamp = datetime.now(KST).strftime('%H:%M:%S')
        with self._lock:
            self._logs.append(f'[{stamp}] {message}')
        if notify:
            self._emit_update()

    def _refresh_environment_probe(self, *, notify: bool = True) -> None:
        found = self._safe_find_games()
        preset_active = False
        preset_ship: str | None = None
        try:
            inst = Path(self._settings.install_root) if self._settings.install_root else None
            pst = self._preset_status_fn(install_root=inst)
            preset_active = bool(pst.get('active'))
            raw_ship = pst.get('ship_preset')
            preset_ship = str(raw_ship) if isinstance(raw_ship, str) and raw_ship else None
        except Exception:
            pass
        self.refresh_install_source(notify=False)
        with self._lock:
            self._game_detected = bool(found)
            self._game_pid = found[0].get('pid') if len(found) == 1 else None
            self._preset_active = preset_active
            self._preset_ship_name = preset_ship
        if notify:
            self._emit_update()

    @property
    def install_source(self) -> str:
        with self._lock:
            return self._install_source

    def refresh_install_source(self, *, notify: bool = False) -> str:
        try:
            source = classify_install_source(self._discover_install_fn(self._settings.install_root))
        except Exception:
            source = 'unknown'
        with self._lock:
            changed = source != self._install_source
            self._install_source = source
        if notify and changed:
            self._emit_update()
        return source

    def _safe_find_games(self) -> list[dict]:
        try:
            found = self._process_finder('EliteDangerous64.exe')
            return list(found) if isinstance(found, (list, tuple)) else []
        except Exception:
            return []

    def snapshot(self) -> LauncherSnapshot:
        with self._lock:
            phase, install_source = self._phase, self._install_source
            label = launching_phase_label(install_source) if phase == 'launching_game' and install_source in ('epic', 'standalone') else phase_label(phase)
            nvda_status = self._format_nvda_status_locked()
            last_error = self._format_last_error_locked()
            status_text = render_launcher_status_text(
                phase=phase,
                label=label,
                game_detected=self._game_detected,
                game_pid=self._game_pid,
                attach_mode=self._attach_mode,
                preset_active=self._preset_active,
                preset_ship_name=self._preset_ship_name,
                nvda_status=nvda_status,
                settings=self._settings,
                build_id=self._build_id,
                last_error=last_error,
            )
            active_or_waiting = self._desired_active and phase in {
                'waiting_for_game', 'launching_game', 'connecting', 'connected',
            }
            return LauncherSnapshot(
                phase=phase,
                phase_label=label,
                game_detected=self._game_detected,
                game_pid=self._game_pid,
                attach_mode=self._attach_mode,
                build_id=self._build_id,
                nvda_status=nvda_status,
                preset_active=self._preset_active,
                preset_ship_name=self._preset_ship_name,
                settings=self._settings,
                last_error=last_error,
                status_text=status_text,
                log_lines=tuple(self._logs),
                active_or_waiting=active_or_waiting,
                install_source=install_source,
            )

    def start(self) -> None:
        with self._lock:
            if self._supervisor is not None and self._supervisor.is_alive():
                return
            self._closing.clear()
            if self._settings.auto_attach:
                self._desired_active = True
            self._supervisor = threading.Thread(
                target=self._supervisor_loop, name='launcher-supervisor', daemon=True,
            )
            self._supervisor.start()
        self._wake.set()
        self._emit_update()

    def start_or_resume(self) -> None:
        self._reload_settings_from_disk_if_changed(notify=False)
        with self._lock:
            self._desired_active = True
            self._clear_error_locked()
        self._append_log(i18n.pick('접근성 안내 연결을 시작합니다.', 'Starting accessibility guidance.'))
        self._wake.set()

    def pause_mod(self) -> None:
        with self._lock:
            self._desired_active = False
            self._reconnect_requested = False
            worker = self._worker
            if worker is not None:
                self._phase = 'stopping'
        self._append_log(
            i18n.pick(
                '접근성 안내 일시정지를 요청했습니다 (게임은 유지됩니다).',
                'Requested pause of accessibility guidance (game stays running).',
            ),
        )
        if worker is not None:
            worker.request_stop()
        self._wake.set()
        self._emit_update()

    def reconnect_mod(self) -> None:
        with self._lock:
            self._desired_active = True
            self._reconnect_requested = True
            self._clear_error_locked()
            worker = self._worker
            if worker is not None:
                self._phase = 'stopping'
        self._append_log(
            i18n.pick(
                '게임을 유지한 채 모드 재연결을 시작합니다.',
                'Reconnecting accessibility mod while keeping the game running.',
            ),
        )
        if worker is not None:
            worker.request_stop()
        self._wake.set()
        self._emit_update()

    def update_setting(
        self,
        *,
        verbosity: str | None = None,
        horizon_beacon_enabled: bool | None = None,
        post_jump_avoidance_enabled: bool | None = None,
        auto_attach: bool | None = None,
        language: str | None = None,
        proximity_audio_enabled: bool | None = None,
        seamless_post_jump_beacon: bool | None = None,
        eddn_enabled: bool | None = None,
        auto_check_updates: bool | None = None,
        mining_sonar_enabled: bool | None = None,
        audio_volume_percent: int | None = None,
        celestial_guard_mode: str | None = None,
        post_jump_behavior: str | None = None,
        beacon_detour_policy: str | None = None,
        celestial_audio_mode: str | None = None,
    ) -> LauncherSettings:
        with self._lock:
            updated = merge_launcher_settings(
                self._settings,
                verbosity=verbosity,
                horizon_beacon_enabled=horizon_beacon_enabled,
                post_jump_avoidance_enabled=post_jump_avoidance_enabled,
                auto_attach=auto_attach,
                language=language,
                proximity_audio_enabled=proximity_audio_enabled,
                seamless_post_jump_beacon=seamless_post_jump_beacon,
                eddn_enabled=eddn_enabled,
                auto_check_updates=auto_check_updates,
                mining_sonar_enabled=mining_sonar_enabled,
                audio_volume_percent=audio_volume_percent,
                celestial_guard_mode=celestial_guard_mode,
                post_jump_behavior=post_jump_behavior,
                beacon_detour_policy=beacon_detour_policy,
                celestial_audio_mode=celestial_audio_mode,
            )
            self._settings = save_launcher_settings(self.project, updated)
            self._settings_revision += 1
            self._settings_file_sha256 = self._read_settings_file_sha256()
            worker = self._worker
        if language is not None:
            i18n.set_language(self._settings.language)
        if audio_volume_percent is not None:
            set_synthizer_master_gain(audio_volume_percent_to_gain(self._settings.audio_volume_percent))
        if worker is not None and hasattr(worker, 'apply_settings'):
            worker.apply_settings(self._settings)
        self._append_log(format_settings_saved_log(self._settings))
        return self._settings

    def apply_preset(self) -> dict[str, Any]:
        inst = Path(self._settings.install_root) if self._settings.install_root else None
        result = self._preset_apply_fn(install_root=inst)
        with self._lock:
            self._preset_active = bool(result.get('active'))
            self._preset_ship_name = result.get('ship_preset')
            worker = self._worker
        if worker is not None and hasattr(worker, 'reload_bindings'):
            worker.reload_bindings()
        msg = i18n.pick(
            'EliteAccessKeyboard 키보드 프리셋을 적용했습니다.',
            'Applied the EliteAccessKeyboard flight preset.',
        )
        if result.get('controller_actions_kept'):
            msg += ' ' + i18n.pick('조종 장치 설정을 유지했습니다.', 'Your controller settings were kept.')
        replaced = result.get('controller_buttons_replaced')
        if replaced:
            msg += ' ' + i18n.t(
                '다음 동작은 버튼이 두 개여서 두 번째 버튼이 키보드 키로 바뀌었습니다: {actions}.',
                'These actions had two controller buttons, and a key replaced the second one: {actions}.',
                actions=', '.join(replaced),
            )
        self._speak_notice(msg)
        self._append_log(msg)
        return result

    def restore_preset(self) -> dict[str, Any]:
        inst = Path(self._settings.install_root) if self._settings.install_root else None
        result = self._preset_restore_fn(install_root=inst)
        with self._lock:
            self._preset_active = bool(result.get('active'))
            self._preset_ship_name = result.get('ship_preset')
            worker = self._worker
        if worker is not None and hasattr(worker, 'reload_bindings'):
            worker.reload_bindings()
        msg = i18n.pick(
            '이전 키보드 프리셋 설정으로 복원했습니다.',
            'Restored the previous keyboard preset.',
        )
        self._speak_notice(msg)
        self._append_log(msg)
        return result

    def _speak_notice(self, text: str) -> bool:
        try:
            backend = self._speech_factory()
            if backend.available():
                backend.speak(text, interrupt=True)
                with self._lock:
                    self._nvda_state = 'available'
                    self._nvda_detail = str(getattr(backend, 'name', 'prism') or 'prism')
                return True
            with self._lock:
                self._nvda_state = 'unavailable'
                self._nvda_detail = None
            return False
        except Exception as error:
            with self._lock:
                self._nvda_state = 'error'
                self._nvda_detail = type(error).__name__
            return False

    def test_speech(self) -> bool:
        ok = self._speak_notice(
            i18n.pick(
                'Elite Dangerous 접근성 실행기 음성 출력이 정상 작동 중입니다.',
                'Elite Dangerous Accessibility Launcher speech output is working normally.',
            ),
        )
        self._append_log(
            i18n.pick('NVDA/Prism 음성 테스트를 완료했습니다.', 'NVDA/Prism speech test completed.')
            if ok
            else i18n.pick(
                'NVDA/Prism 음성 출력에 연결하지 못했습니다.',
                'Could not connect to NVDA/Prism speech output.',
            ),
        )
        return ok

    def shortcut_help_text(self) -> str:
        return shortcut_help_text()

    def open_launcher_via_steam(self) -> bool:
        """Open Elite Dangerous Launcher via Steam without auto-selecting versions or auto-clicking Play."""
        found = self._safe_find_games()
        if found:
            self._append_log(
                i18n.pick(
                    '게임이 이미 실행 중입니다. 자동으로 연결합니다.',
                    'Game is already running. Attaching automatically.',
                ),
            )
            self._speak_notice(
                i18n.pick(
                    '게임이 이미 실행 중입니다. 접근성 안내를 연결합니다.',
                    'Game is already running. Connecting accessibility guidance.',
                ),
            )
            self.start_or_resume()
            return False
        with self._lock:
            if self._launch_thread is not None and self._launch_thread.is_alive():
                return False
            self._desired_active = True
            self._phase = 'launching_game'
            self._clear_error_locked()
            self._launch_stop.clear()
            install_source = self._install_source
            self._launch_thread = threading.Thread(target=self._run_steam_launch, name='launcher-steam-start', daemon=True)
            self._launch_thread.start()
        self._append_log(format_open_launcher_log(install_source))
        self._emit_update()
        return True

    def launch_game_via_steam(self) -> bool:
        """Backward-compatible alias for opening the Elite Dangerous Launcher."""
        return self.open_launcher_via_steam()

    def _run_steam_launch(self) -> None:
        try:
            install = self._discover_install_fn(self._settings.install_root)
            detected_source = classify_install_source(install)
            with self._lock:
                self._install_source = detected_source
            desktop = self._desktop_factory(self.project)
            with self._launcher_uia_lock:
                if self._launch_stop.is_set():
                    raise DesktopCancelled('launch cancelled')
                if isinstance(desktop, Desktop):
                    desktop.launcher(install['launcher'], stop=self._launch_stop, timeout=45.0)
                else:
                    desktop.launcher(install['launcher'], stop=self._launch_stop)
            with self._lock:
                if self._phase == 'launching_game':
                    self._phase = 'waiting_for_game'
            self._append_log(
                i18n.pick(
                    'Elite Dangerous 런처가 열렸습니다. 런처 탭에서 버전을 확인하고 실행해 주세요.',
                    'Elite Dangerous Launcher is open. Check your version and start the game from the Launcher tab.',
                ),
            )
        except DesktopCancelled:
            with self._lock:
                if self._phase == 'launching_game':
                    self._phase = 'waiting_for_game'
            self._append_log(
                i18n.pick('런처 열기 요청이 취소되었습니다.', 'Launcher open request was cancelled.'),
            )
        except Exception as error:
            with self._lock:
                self._set_error_locked('raw', str(error))
                if self._phase == 'launching_game':
                    self._phase = 'waiting_for_game'
            self._append_log(
                i18n.t(
                    '런처 열기 요청 중 오류: {error}',
                    'Error opening launcher: {error}',
                    error=error,
                ),
            )
        finally:
            self._wake.set()
            self._emit_update()

    def build_restart_argv(self, *, current_pid: int | None = None) -> list[str]:
        pid = os.getpid() if current_pid is None else int(current_pid)
        exe = Path(sys.executable)
        pythonw = exe.with_name('pythonw.exe')
        interpreter = str(pythonw if pythonw.is_file() else exe)
        argv = [
            interpreter, '-m', 'elite_access.launcher_window',
            '--project', str(self.project),
            '--wait-pid', str(pid),
        ]
        if self._settings.install_root:
            argv.extend(['--install-root', self._settings.install_root])
        return argv

    def spawn_replacement_launcher(self) -> subprocess.Popen:
        argv = self.build_restart_argv()
        return subprocess.Popen(
            argv,
            cwd=str(self.project),
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )

    def shutdown(self, timeout: float = 5.0) -> None:
        self._closing.set()
        self._launch_stop.set()
        with self._lock:
            self._desired_active = False
            self._reconnect_requested = False
            worker = self._worker
            sup = self._supervisor
        if worker is not None:
            worker.request_stop()
        self._wake.set()
        if sup is not None and sup.is_alive() and threading.current_thread() is not sup:
            sup.join(timeout=timeout)

    def _on_worker_state(self, worker_state: dict) -> None:
        wphase = worker_state.get('phase')
        with self._lock:
            apply_runner_telemetry_locked(self, worker_state)
            if worker_state.get('game_attach_mode'):
                self._attach_mode = str(worker_state['game_attach_mode'])
            if wphase == PRODUCT_ACTIVE:
                self._phase = 'connected'
                self._clear_error_locked()
            elif wphase in {'preflight', 'product_starting'}:
                self._phase = 'connecting'
            elif wphase == 'waiting_for_game':
                self._phase = 'waiting_for_game'
            elif wphase == PRODUCT_RECOVERY:
                self._phase = 'stopping'
            elif wphase == 'failed' and worker_state.get('last_error'):
                self._set_error_locked('raw', str(worker_state['last_error']))
        self._emit_update()

    @staticmethod
    def _cleanup_aborted_worker(worker: Any) -> None:
        cleanup_aborted_worker(worker)

    def _read_settings_file_sha256(self) -> str | None:
        return read_settings_file_sha256(self.project)

    def _reload_settings_from_disk_if_changed(self, *, notify: bool = True) -> bool:
        with self._lock:
            start_rev = self._settings_revision
            prev_sha = self._settings_file_sha256
            cli_root = self._cli_install_root

        changed_on_disk, digest, loaded = load_settings_if_changed(
            self.project, prev_sha, cli_install_root=cli_root,
        )
        if not changed_on_disk or loaded is None:
            return False

        with self._lock:
            if self._settings_revision != start_rev or digest == self._settings_file_sha256:
                return False
            self._settings_file_sha256 = digest
            if loaded == self._settings:
                return False
            prev_lang = self._settings.language
            prev_vol = self._settings.audio_volume_percent
            self._settings = loaded
            self._settings_revision += 1
            new_lang = self._settings.language
            new_vol = self._settings.audio_volume_percent
            new_settings = self._settings
            worker = self._worker

        if new_lang != prev_lang:
            i18n.set_language(new_lang)
        if new_vol != prev_vol:
            set_synthizer_master_gain(audio_volume_percent_to_gain(new_vol))
        if worker is not None and hasattr(worker, 'apply_settings'):
            worker.apply_settings(new_settings)
        if notify:
            self._emit_update()
        return True

    def _external_product_runner_state(self) -> dict[str, Any] | None:
        return read_external_product_runner_state(
            self.project, read_state_fn=runtime_manager.read_state,
        )

    def _sync_external_runner_state(self, ext_state: dict[str, Any]) -> bool:
        ext_runner = ext_state.get('runner') or {}
        ext_pid = ext_runner.get('pid')
        ext_session = ext_state.get('session_id')
        ext_key = (ext_pid, str(ext_session) if ext_session is not None else None)
        ext_phase = map_external_runner_phase(ext_state.get('phase'))
        should_log = False
        with self._lock:
            if self._closing.is_set():
                self._phase = 'idle'
                aborted = True
            elif not self._desired_active:
                self._phase = 'paused'
                if self._attach_mode == 'external_runner':
                    self._attach_mode = None
                aborted = True
            else:
                aborted = False
                self._phase = ext_phase
                self._attach_mode = 'external_runner'
                self._clear_error_locked()
                apply_runner_telemetry_locked(self, ext_state)
                if self._external_runner_logged != ext_key:
                    self._external_runner_logged = ext_key
                    should_log = True
        if aborted:
            self._emit_update()
            return self._closing.is_set()
        if should_log:
            self._append_log(
                i18n.t(
                    '외부 접근성 실행기(PID {pid})가 이미 실행 중이어서 상태를 동기화합니다.',
                    'External accessibility runner (PID {pid}) is already active; syncing status.',
                    pid=ext_pid,
                ),
            )
        else:
            self._emit_update()
        return False

    def _build_worker_config(self) -> dict[str, Any]:
        self._reload_settings_from_disk_if_changed(notify=False)
        with self._lock:
            settings_snapshot = self._settings
        return build_product_worker_config(self.project, settings_snapshot)

    def _supervisor_loop(self) -> None:
        while not self._closing.is_set():
            self._reload_settings_from_disk_if_changed(notify=False)
            with self._lock:
                want_active = self._desired_active
                reconnecting = self._reconnect_requested
                self._reconnect_requested = False

            found = self._safe_find_games()
            with self._lock:
                self._game_detected = bool(found)
                self._game_pid = found[0].get('pid') if len(found) == 1 else None

            ext_state = self._external_product_runner_state()
            if ext_state is None:
                with self._lock:
                    self._external_runner_logged = None
                    if self._attach_mode == 'external_runner':
                        self._attach_mode = None

            if not want_active:
                with self._lock:
                    if self._phase not in {'idle', 'paused'}:
                        self._phase = 'paused'
                    if self._attach_mode == 'external_runner':
                        self._attach_mode = None
                self._emit_update()
                self._wake.wait(self.POLL_WAIT_SECONDS)
                self._wake.clear()
                continue

            if ext_state is not None:
                if self._sync_external_runner_state(ext_state):
                    break
                self._wake.wait(self.POLL_WAIT_SECONDS)
                self._wake.clear()
                continue

            if not found:
                with self._lock:
                    launching = self._phase == 'launching_game' or (
                        self._launch_thread is not None and self._launch_thread.is_alive()
                    )
                    if not launching:
                        self._phase = 'waiting_for_game'
                    self._attach_mode = None
                self._emit_update()
                self._wake.wait(self.POLL_WAIT_SECONDS)
                self._wake.clear()
                continue

            if len(found) > 1:
                with self._lock:
                    self._phase = 'error'
                    self._set_error_locked('multiple_game_processes')
                self._emit_update()
                self._wake.wait(self.POLL_WAIT_SECONDS * 2)
                self._wake.clear()
                continue

            # Game is running — start an in-process read-only attached ProductWorker.
            with self._lock:
                if self._closing.is_set() or not self._desired_active:
                    self._phase = 'idle' if self._closing.is_set() else 'paused'
                    aborted_before_create = True
                else:
                    self._phase = 'connecting'
                    self._clear_error_locked()
                    aborted_before_create = False
            if aborted_before_create:
                self._emit_update()
                if self._closing.is_set():
                    break
                continue
            self._append_log(format_worker_attach_log(found[0]['pid'], reconnecting=reconnecting))

            config = self._build_worker_config()
            worker = None
            try:
                worker = self._worker_factory(config, on_state_change=self._on_worker_state)
                with self._lock:
                    if self._closing.is_set() or not self._desired_active:
                        self._phase = 'idle' if self._closing.is_set() else 'paused'
                        aborted_before_run = True
                    else:
                        self._worker = worker
                        aborted_before_run = False
                if aborted_before_run:
                    self._cleanup_aborted_worker(worker)
                    if self._closing.is_set():
                        self._emit_update()
                        break
                    self._append_log(
                        i18n.pick(
                            '접근성 안내를 일시정지했습니다 (게임은 계속 실행됩니다).',
                            'Paused accessibility guidance (game keeps running).',
                        ),
                    )
                    continue
                worker.run()
                wstate = getattr(worker, 'state', {}) or {}
                with self._lock:
                    self._worker = None
                    outcome = classify_worker_exit(
                        wstate,
                        closing=self._closing.is_set(),
                        desired_active=self._desired_active,
                        reconnect_requested=self._reconnect_requested,
                    )
                    self._phase = outcome.phase
                    self._desired_active = outcome.desired_active
                    if outcome.clear_game:
                        self._game_detected = False
                        self._game_pid = None
                    if outcome.clear_attach_mode:
                        self._attach_mode = None
                    if outcome.error_text:
                        self._set_error_locked('raw', outcome.error_text)
                if outcome.external_stopped:
                    self._reload_settings_from_disk_if_changed(notify=False)
                exit_log = format_worker_exit_log(outcome)
                if exit_log:
                    self._append_log(exit_log)
                self._emit_update()
            except Exception as error:
                with self._lock:
                    self._worker = None
                    closing = self._closing.is_set()
                    if closing:
                        self._phase = 'idle'
                    elif not self._desired_active:
                        self._phase = 'paused'
                    else:
                        self._phase = 'error'
                        self._set_error_locked('raw', str(error))
                        self._desired_active = False
                if not closing:
                    self._append_log(i18n.t('연결 실패: {error}', 'Attach failed: {error}', error=error))
                self._emit_update()
            if self._closing.is_set():
                break
            self._wake.wait(0.2)
            self._wake.clear()
