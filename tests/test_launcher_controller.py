"""Unit tests for LauncherController headless lifecycle and live-attach orchestration."""
from __future__ import annotations

from pathlib import Path
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from elite_access import i18n
from elite_access.desktop import Desktop, LIVE_HORIZONS_PRODUCT
from elite_access.launcher_controller import (
    LauncherController,
    language_label,
    phase_label,
    shortcut_help_text,
    verbosity_label,
)
from elite_access.launcher_settings import LauncherSettings, load_launcher_settings, save_launcher_settings
from elite_access.runtime import PRODUCT_ACTIVE


class _FakeWorker:
    def __init__(self, config: dict, *, on_state_change=None, exit_reason: str | None = None):
        self.config = config
        self.on_state_change = on_state_change
        self.exit_reason = exit_reason
        self.stop_event = threading.Event()
        self.started = threading.Event()
        self.applied_settings: list[LauncherSettings] = []
        self.bindings_reloaded = 0
        self.state = {
            'phase': 'preflight',
            'game': {'pid': 4242, 'creation': 1, 'path': r'C:\Games\EliteDangerous64.exe'},
            'game_attach_mode': 'attached_readonly',
            'build_id': 'ed5a8f8cd10f9a80' * 4,
            'nvda': 'available',
            'speech_backend': 'prism',
            'last_error': None,
            'stop_reason': None,
        }

    def request_stop(self) -> None:
        self.stop_event.set()

    def apply_settings(self, settings: LauncherSettings) -> None:
        self.applied_settings.append(settings)

    def reload_bindings(self) -> None:
        self.bindings_reloaded += 1

    def run(self) -> None:
        self.state['phase'] = PRODUCT_ACTIVE
        if callable(self.on_state_change):
            self.on_state_change(dict(self.state))
        self.started.set()
        self.stop_event.wait(3.0)
        self.state['stop_reason'] = self.exit_reason or 'requested'
        self.state['phase'] = 'closed'


def _wait_until(pred, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())


class LauncherControllerTests(unittest.TestCase):
    def setUp(self):
        self._prev_lang = i18n.get_language_setting()
        self.addCleanup(i18n.set_language, self._prev_lang)
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.project = Path(self.td.name)

    def test_auto_attaches_to_running_game_and_supports_live_pause_resume_reconnect(self):
        created: list[_FakeWorker] = []

        def make_worker(config, *, on_state_change=None):
            w = _FakeWorker(config, on_state_change=on_state_change)
            created.append(w)
            return w

        ctrl = LauncherController(
            self.project,
            worker_factory=make_worker,
            process_finder=lambda _exe: [{'pid': 4242, 'creation': 1, 'path': r'C:\Games\EliteDangerous64.exe'}],
            preset_status_fn=lambda **_kw: {'active': True, 'ship_preset': 'EliteAccessKeyboard'},
            speech_factory=lambda: Mock(available=Mock(return_value=True), name='prism'),
        )
        ctrl.POLL_WAIT_SECONDS = 0.05
        self.addCleanup(ctrl.shutdown)

        ctrl.start()
        self.assertTrue(_wait_until(lambda: ctrl.snapshot().phase == 'connected'))
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].config['attach_existing'])
        self.assertFalse(created[0].config['auto_launch'])
        self.assertTrue(created[0].config['exit_on_stop'])

        # Live settings update propagates immediately into running worker + persists to disk
        ctrl.update_setting(verbosity='verbose', horizon_beacon_enabled=False, proximity_audio_enabled=False)
        self.assertEqual(len(created[0].applied_settings), 1)
        self.assertEqual(created[0].applied_settings[0].verbosity, 'verbose')
        self.assertFalse(created[0].applied_settings[0].horizon_beacon_enabled)
        self.assertFalse(created[0].applied_settings[0].proximity_audio_enabled)
        persisted = load_launcher_settings(self.project)
        self.assertEqual(persisted.verbosity, 'verbose')
        self.assertFalse(persisted.proximity_audio_enabled)

        # Reconnect spawns a fresh worker without touching the game
        ctrl.reconnect_mod()
        self.assertTrue(_wait_until(lambda: len(created) == 2 and ctrl.snapshot().phase == 'connected'))

        # Pause detaches cleanly and keeps controller in paused state
        ctrl.pause_mod()
        self.assertTrue(_wait_until(lambda: ctrl.snapshot().phase == 'paused'))
        self.assertFalse(ctrl.snapshot().active_or_waiting)

        # Resume attaches again cleanly
        ctrl.start_or_resume()
        self.assertTrue(_wait_until(lambda: len(created) == 3 and ctrl.snapshot().phase == 'connected'))

    def test_waits_for_game_then_attaches_and_returns_to_waiting_after_game_exit(self):
        running = {'games': []}
        created: list[_FakeWorker] = []

        def make_worker(config, *, on_state_change=None):
            w = _FakeWorker(config, on_state_change=on_state_change, exit_reason='game_exited')
            created.append(w)
            return w

        ctrl = LauncherController(
            self.project,
            worker_factory=make_worker,
            process_finder=lambda _exe: list(running['games']),
            preset_status_fn=lambda **_kw: {'active': False, 'ship_preset': 'KeyboardMouseOnly'},
        )
        ctrl.POLL_WAIT_SECONDS = 0.05
        self.addCleanup(ctrl.shutdown)

        ctrl.start()
        self.assertTrue(_wait_until(lambda: ctrl.snapshot().phase == 'waiting_for_game'))
        self.assertEqual(len(created), 0)

        # Game starts externally -> controller auto-attaches
        running['games'] = [{'pid': 7777, 'creation': 2, 'path': r'C:\Games\EliteDangerous64.exe'}]
        self.assertTrue(_wait_until(lambda: ctrl.snapshot().phase == 'connected'))
        self.assertEqual(len(created), 1)

        # Game exits naturally -> worker ends, controller returns to waiting_for_game
        running['games'] = []
        created[0].request_stop()
        self.assertTrue(_wait_until(lambda: ctrl.snapshot().phase == 'waiting_for_game'))

    def test_preset_speech_and_steam_skip_when_already_running(self):
        save_launcher_settings(self.project, LauncherSettings(auto_attach=False))
        fake_backend = Mock(available=Mock(return_value=True), name='prism')
        desktop_cls = Mock()
        ctrl = LauncherController(
            self.project,
            process_finder=lambda _exe: [{'pid': 9001, 'creation': 3, 'path': r'C:\Games\EliteDangerous64.exe'}],
            speech_factory=lambda: fake_backend,
            preset_status_fn=lambda **_kw: {'active': False, 'ship_preset': 'KeyboardMouseOnly'},
            preset_apply_fn=lambda **_kw: {'active': True, 'ship_preset': 'EliteAccessKeyboard'},
            preset_restore_fn=lambda **_kw: {'active': False, 'ship_preset': 'KeyboardMouseOnly'},
            desktop_factory=desktop_cls,
        )
        self.addCleanup(ctrl.shutdown)

        # Steam launch is skipped when game is already running
        self.assertFalse(ctrl.launch_game_via_steam())
        desktop_cls.assert_not_called()

        # Preset apply / restore + NVDA speech test
        res_apply = ctrl.apply_preset()
        self.assertTrue(res_apply['active'])
        self.assertTrue(ctrl.snapshot().preset_active)

        ctrl._preset_apply_fn = lambda **_kw: {
            'active': True, 'ship_preset': 'EliteAccessKeyboard',
            'controller_actions_kept': 2, 'controller_buttons_replaced': ['Primary Fire / Scan'],
        }
        with i18n.use_language('en'):
            ctrl.apply_preset()
        spoken = fake_backend.speak.call_args.args[0]
        self.assertIn('Your controller settings were kept.', spoken)
        self.assertIn('replaced the second one: Primary Fire / Scan.', spoken)

        res_restore = ctrl.restore_preset()
        self.assertFalse(res_restore['active'])
        self.assertFalse(ctrl.snapshot().preset_active)

        self.assertTrue(ctrl.test_speech())
        self.assertIn('Elite Dangerous', ctrl.shortcut_help_text())

        argv = ctrl.build_restart_argv(current_pid=12345)
        self.assertIn('--wait-pid', argv)
        self.assertIn('12345', argv)
        self.assertIn('elite_access.launcher_window', argv)

    def test_language_initialization_install_root_preservation_and_live_worker_push(self):
        save_launcher_settings(
            self.project,
            LauncherSettings(language='en', auto_attach=True, proximity_audio_enabled=False),
        )
        created: list[_FakeWorker] = []
        updates = []

        def make_worker(config, *, on_state_change=None):
            w = _FakeWorker(config, on_state_change=on_state_change)
            created.append(w)
            return w

        ctrl = LauncherController(
            self.project,
            install_root=r'C:\Custom\Elite',
            on_update=updates.append,
            worker_factory=make_worker,
            process_finder=lambda _exe: [{'pid': 4242, 'creation': 1, 'path': r'C:\Games\EliteDangerous64.exe'}],
            preset_status_fn=lambda **_kw: {'active': True, 'ship_preset': 'EliteAccessKeyboard'},
            speech_factory=lambda: Mock(available=Mock(return_value=True), name='prism'),
        )
        ctrl.POLL_WAIT_SECONDS = 0.05
        self.addCleanup(ctrl.shutdown)

        # Init synced i18n to persisted language='en' and kept it despite install_root override
        self.assertEqual(i18n.get_language_setting(), 'en')
        self.assertEqual(i18n.current_language(), 'en')
        self.assertEqual(ctrl.snapshot().settings.language, 'en')
        self.assertEqual(ctrl.snapshot().settings.install_root, r'C:\Custom\Elite')
        self.assertFalse(ctrl.snapshot().settings.proximity_audio_enabled)

        ctrl.start()
        self.assertTrue(_wait_until(lambda: ctrl.snapshot().phase == 'connected'))
        snap_en = ctrl.snapshot()
        self.assertEqual(snap_en.phase_label, 'Connected (accessibility active)')
        self.assertIn('Mod status: Connected (accessibility active)', snap_en.status_text)
        self.assertIn('read-only live attach', snap_en.status_text)
        self.assertIn('OK (prism)', snap_en.nvda_status)
        self.assertIn('Language: English', snap_en.status_text)

        # Switching language live updates i18n, persists JSON, notifies listener, and pushes into worker
        updates.clear()
        ctrl.update_setting(language='ko')
        self.assertEqual(i18n.get_language_setting(), 'ko')
        self.assertEqual(i18n.current_language(), 'ko')
        self.assertEqual(load_launcher_settings(self.project).language, 'ko')
        self.assertEqual(len(created[0].applied_settings), 1)
        self.assertEqual(created[0].applied_settings[0].language, 'ko')
        self.assertTrue(updates)
        self.assertIn('모드 상태: 연결됨 (접근성 안내 활성)', updates[-1].status_text)
        self.assertIn('정상 (prism)', updates[-1].nvda_status)
        self.assertIn('언어: 한국어', updates[-1].status_text)

    def test_bilingual_helpers_snapshots_notices_and_help_ko_and_en(self):
        with i18n.use_language('ko'):
            self.assertEqual(phase_label('idle'), '대기 중')
            self.assertEqual(phase_label('connected'), '연결됨 (접근성 안내 활성)')
            self.assertEqual(verbosity_label('quiet'), '조용함 (quiet)')
            self.assertEqual(language_label('auto'), '자동 (Windows)')
            self.assertEqual(language_label('ko'), '한국어')
            self.assertEqual(language_label('en'), 'English')
            self.assertIn('왼쪽 Alt + P', shortcut_help_text())

        with i18n.use_language('en'):
            self.assertEqual(phase_label('idle'), 'Idle')
            self.assertEqual(phase_label('connected'), 'Connected (accessibility active)')
            self.assertEqual(verbosity_label('quiet'), 'Quiet')
            self.assertEqual(verbosity_label('normal'), 'Normal')
            self.assertEqual(verbosity_label('verbose'), 'Verbose')
            self.assertEqual(language_label('auto'), 'Auto (Windows)')
            self.assertEqual(language_label('ko'), 'Korean')
            self.assertEqual(language_label('en'), 'English')
            self.assertIn('Left Alt + P', shortcut_help_text())

        # Speech notices & dynamic NVDA/preset snapshot rendering in both KO and EN
        spoken: list[str] = []
        fake_backend = Mock(available=Mock(return_value=True))
        fake_backend.name = 'prism'
        fake_backend.speak.side_effect = lambda text, **_kw: spoken.append(text)
        save_launcher_settings(self.project, LauncherSettings(auto_attach=False, language='ko'))
        ctrl = LauncherController(
            self.project,
            process_finder=lambda _exe: [],
            speech_factory=lambda: fake_backend,
            preset_status_fn=lambda **_kw: {'active': False, 'ship_preset': 'KeyboardMouseOnly'},
            preset_apply_fn=lambda **_kw: {'active': True, 'ship_preset': 'EliteAccessKeyboard'},
            preset_restore_fn=lambda **_kw: {'active': False, 'ship_preset': 'KeyboardMouseOnly'},
        )
        self.addCleanup(ctrl.shutdown)

        with i18n.use_language('ko'):
            snap = ctrl.snapshot()
            self.assertEqual(snap.nvda_status, '미확인')
            self.assertIn('미적용 (현재: KeyboardMouseOnly)', snap.status_text)
            self.assertTrue(ctrl.test_speech())
            self.assertIn('정상 작동 중', spoken[-1])
            ctrl.apply_preset()
            self.assertIn('적용했습니다', spoken[-1])
            ctrl.restore_preset()
            self.assertIn('복원했습니다', spoken[-1])

        with i18n.use_language('en'):
            snap = ctrl.snapshot()
            self.assertEqual(snap.nvda_status, 'OK (prism)')
            self.assertIn('Mod status: Idle', snap.status_text)
            self.assertIn('Game status: Not running', snap.status_text)
            self.assertIn('Not applied (current: KeyboardMouseOnly)', snap.status_text)
            self.assertTrue(ctrl.test_speech())
            self.assertIn('working normally', spoken[-1])
            ctrl.apply_preset()
            self.assertIn('Applied the EliteAccessKeyboard', spoken[-1])
            ctrl.restore_preset()
            self.assertIn('Restored the previous keyboard preset', spoken[-1])
            self.assertIn('Left Alt + P', ctrl.shortcut_help_text())

    def test_steam_open_launcher_only_never_auto_selects_version_or_clicks_play_ko_and_en(self):
        launcher_proc = {'pid': 5150, 'creation': 9001, 'hwnd': 123456, 'path': r'C:\Games\EDLaunch.exe'}

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                save_launcher_settings(self.project, LauncherSettings(auto_attach=False, language=lang))
                fake_backend = Mock(available=Mock(return_value=True))
                fake_backend.name = 'prism'

                fake_desktop = Mock()
                fake_desktop.launcher.return_value = launcher_proc

                ctrl = LauncherController(
                    self.project,
                    process_finder=lambda _exe: [],
                    speech_factory=lambda: fake_backend,
                    preset_status_fn=lambda **_kw: {'active': False, 'ship_preset': 'KeyboardMouseOnly'},
                    discover_install_fn=lambda _root: {'launcher': r'C:\Games\EDLaunch.exe'},
                    desktop_factory=lambda _proj: fake_desktop,
                )
                self.addCleanup(ctrl.shutdown)

                with i18n.use_language(lang):
                    ctrl._run_steam_launch()

                fake_desktop.launcher.assert_called_once()
                fake_desktop.ensure_live_horizons.assert_not_called()
                fake_desktop.call.assert_not_called()
                snap = ctrl.snapshot()
                self.assertIsNone(snap.last_error)
                if lang == 'ko':
                    self.assertTrue(any('런처가 열렸습니다' in line for line in snap.log_lines))
                else:
                    self.assertTrue(any('Elite Dangerous Launcher is open' in line for line in snap.log_lines))

    def test_waiting_for_game_never_auto_switches_open_launcher_ko_and_en(self):
        launcher_v1 = {'pid': 7001, 'creation': 111, 'hwnd': 50001, 'path': r'C:\Games\EDLaunch.exe'}

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                save_launcher_settings(self.project, LauncherSettings(auto_attach=True, language=lang))
                fake_backend = Mock(available=Mock(return_value=True))
                fake_backend.name = 'prism'

                state_box = {'polls': 0}

                def fake_find(exe_name: str) -> list[dict]:
                    if exe_name == 'EliteDangerous64.exe':
                        state_box['polls'] += 1
                        return []
                    if exe_name == 'EDLaunch.exe':
                        return [launcher_v1]
                    return []

                desktop_factory = Mock()
                ctrl = LauncherController(
                    self.project,
                    process_finder=fake_find,
                    speech_factory=lambda: fake_backend,
                    preset_status_fn=lambda **_kw: {'active': False, 'ship_preset': 'KeyboardMouseOnly'},
                    discover_install_fn=lambda _root: {'launcher': r'C:\Games\EDLaunch.exe'},
                    desktop_factory=desktop_factory,
                )
                ctrl.POLL_WAIT_SECONDS = 0.03
                self.addCleanup(ctrl.shutdown)

                with i18n.use_language(lang):
                    ctrl.start()
                    self.assertTrue(_wait_until(lambda: state_box['polls'] >= 4))
                    desktop_factory.assert_not_called()
                    self.assertEqual(ctrl.snapshot().phase, 'waiting_for_game')
                    ctrl.shutdown()

    def test_supervisor_race_with_pause_mod_during_worker_factory_never_runs_worker_ko_and_en(self):
        class _GuardedWorker(_FakeWorker):
            def __init__(self, config: dict, *, on_state_change=None):
                super().__init__(config, on_state_change=on_state_change)
                self.run_calls = 0
                self.closed = False

            def close(self) -> None:
                self.closed = True

            def run(self) -> None:
                self.run_calls += 1
                super().run()

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                save_launcher_settings(self.project, LauncherSettings(auto_attach=True, language=lang))
                entered_factory = threading.Event()
                allow_factory_return = threading.Event()
                created: list[_GuardedWorker] = []

                def slow_worker_factory(config, *, on_state_change=None):
                    entered_factory.set()
                    self.assertTrue(allow_factory_return.wait(2.0))
                    w = _GuardedWorker(config, on_state_change=on_state_change)
                    created.append(w)
                    return w

                ctrl = LauncherController(
                    self.project,
                    worker_factory=slow_worker_factory,
                    process_finder=lambda exe: (
                        [{'pid': 4242, 'creation': 1, 'path': r'C:\Games\EliteDangerous64.exe'}]
                        if exe == 'EliteDangerous64.exe' else []
                    ),
                    preset_status_fn=lambda **_kw: {'active': True, 'ship_preset': 'EliteAccessKeyboard'},
                    speech_factory=lambda: Mock(available=Mock(return_value=True), name='prism'),
                )
                ctrl.POLL_WAIT_SECONDS = 0.05
                self.addCleanup(ctrl.shutdown)

                with i18n.use_language(lang):
                    ctrl.start()
                    self.assertTrue(entered_factory.wait(2.0))
                    # pause_mod() arrives while worker_factory is still executing and ctrl._worker is None
                    self.assertIsNone(ctrl._worker)
                    ctrl.pause_mod()
                    allow_factory_return.set()

                    self.assertTrue(_wait_until(lambda: ctrl.snapshot().phase == 'paused' and len(created) == 1))
                    # Give supervisor one extra poll cycle to confirm it stays paused and never spawns another worker
                    time.sleep(0.08)
                    self.assertEqual(len(created), 1)
                    self.assertEqual(created[0].run_calls, 0)
                    self.assertTrue(created[0].stop_event.is_set())
                    self.assertTrue(created[0].closed)
                    self.assertIsNone(ctrl._worker)
                    snap = ctrl.snapshot()
                    self.assertEqual(snap.phase, 'paused')
                    self.assertFalse(snap.active_or_waiting)
                    if lang == 'ko':
                        self.assertTrue(any('일시정지' in line for line in snap.log_lines))
                    else:
                        self.assertTrue(any('Paused accessibility guidance' in line for line in snap.log_lines))
                    ctrl.shutdown()

    def test_supervisor_race_with_shutdown_during_worker_factory_never_runs_worker_ko_and_en(self):
        class _GuardedWorker(_FakeWorker):
            def __init__(self, config: dict, *, on_state_change=None):
                super().__init__(config, on_state_change=on_state_change)
                self.run_calls = 0
                self.closed = False

            def close(self) -> None:
                self.closed = True

            def run(self) -> None:
                self.run_calls += 1
                super().run()

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                save_launcher_settings(self.project, LauncherSettings(auto_attach=True, language=lang))
                entered_factory = threading.Event()
                allow_factory_return = threading.Event()
                created: list[_GuardedWorker] = []

                def slow_worker_factory(config, *, on_state_change=None):
                    entered_factory.set()
                    self.assertTrue(allow_factory_return.wait(2.0))
                    w = _GuardedWorker(config, on_state_change=on_state_change)
                    created.append(w)
                    return w

                ctrl = LauncherController(
                    self.project,
                    worker_factory=slow_worker_factory,
                    process_finder=lambda exe: (
                        [{'pid': 4242, 'creation': 1, 'path': r'C:\Games\EliteDangerous64.exe'}]
                        if exe == 'EliteDangerous64.exe' else []
                    ),
                    preset_status_fn=lambda **_kw: {'active': True, 'ship_preset': 'EliteAccessKeyboard'},
                    speech_factory=lambda: Mock(available=Mock(return_value=True), name='prism'),
                )
                ctrl.POLL_WAIT_SECONDS = 0.05
                self.addCleanup(ctrl.shutdown)

                with i18n.use_language(lang):
                    ctrl.start()
                    self.assertTrue(entered_factory.wait(2.0))
                    self.assertIsNone(ctrl._worker)

                    # Start shutdown() concurrently while worker_factory is blocked
                    shutdown_done = threading.Event()
                    def run_shutdown():
                        ctrl.shutdown(timeout=2.0)
                        shutdown_done.set()

                    t = threading.Thread(target=run_shutdown, daemon=True)
                    t.start()
                    self.assertTrue(_wait_until(lambda: ctrl._closing.is_set() and not ctrl._desired_active))
                    allow_factory_return.set()

                    self.assertTrue(shutdown_done.wait(2.0))
                    t.join(timeout=1.0)
                    self.assertEqual(len(created), 1)
                    self.assertEqual(created[0].run_calls, 0)
                    self.assertTrue(created[0].stop_event.is_set())
                    self.assertTrue(created[0].closed)
                    self.assertIsNone(ctrl._worker)
                    self.assertIsNotNone(ctrl._supervisor)
                    self.assertFalse(ctrl._supervisor.is_alive())
                    self.assertEqual(ctrl.snapshot().phase, 'idle')

    def test_steam_open_launcher_error_reports_cleanly_ko_and_en(self):
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                save_launcher_settings(self.project, LauncherSettings(auto_attach=False, language=lang))
                fake_desktop = Mock()
                fake_desktop.launcher.side_effect = RuntimeError('steam unavailable')

                ctrl = LauncherController(
                    self.project,
                    process_finder=lambda _exe: [],
                    speech_factory=lambda: Mock(available=Mock(return_value=True), name='prism'),
                    preset_status_fn=lambda **_kw: {'active': False, 'ship_preset': 'KeyboardMouseOnly'},
                    discover_install_fn=lambda _root: {'launcher': r'C:\Games\EDLaunch.exe'},
                    desktop_factory=lambda _proj: fake_desktop,
                )
                self.addCleanup(ctrl.shutdown)

                with i18n.use_language(lang):
                    with ctrl._lock:
                        ctrl._phase = 'launching_game'
                    ctrl._run_steam_launch()

                snap = ctrl.snapshot()
                self.assertEqual(snap.phase, 'waiting_for_game')
                self.assertEqual(snap.last_error, 'steam unavailable')
                fake_desktop.ensure_live_horizons.assert_not_called()
                fake_desktop.call.assert_not_called()

    def test_external_settings_reload_on_idle_pause_reattach_and_live_worker_ko_and_en(self):
        for start_lang, next_lang in (('ko', 'en'), ('en', 'ko')):
            with self.subTest(start_lang=start_lang, next_lang=next_lang):
                save_launcher_settings(
                    self.project,
                    LauncherSettings(
                        language=start_lang,
                        verbosity='normal',
                        auto_attach=True,
                        install_root=r'C:\Disk\OldRoot',
                    ),
                )
                created: list[_FakeWorker] = []
                lock_free_in_apply: list[bool] = []
                ctrl_holder: list[LauncherController] = []

                class _LockCheckingWorker(_FakeWorker):
                    def apply_settings(self, settings: LauncherSettings) -> None:
                        super().apply_settings(settings)
                        c = ctrl_holder[0]
                        result_box: list[bool] = []

                        def probe_lock():
                            acquired = c._lock.acquire(blocking=False)
                            if acquired:
                                c._lock.release()
                            result_box.append(acquired)

                        t = threading.Thread(target=probe_lock, daemon=True)
                        t.start()
                        t.join(timeout=1.0)
                        lock_free_in_apply.append(bool(result_box and result_box[0]))

                def make_worker(config, *, on_state_change=None):
                    w = _LockCheckingWorker(config, on_state_change=on_state_change)
                    created.append(w)
                    return w

                ctrl = LauncherController(
                    self.project,
                    install_root=r'C:\Cli\InstallRoot',
                    worker_factory=make_worker,
                    process_finder=lambda _exe: [{'pid': 4242, 'creation': 1, 'path': r'C:\Games\EliteDangerous64.exe'}],
                    preset_status_fn=lambda **_kw: {'active': True, 'ship_preset': 'EliteAccessKeyboard'},
                    speech_factory=lambda: Mock(available=Mock(return_value=True), name='prism'),
                )
                ctrl_holder.append(ctrl)
                ctrl.POLL_WAIT_SECONDS = 0.03
                self.addCleanup(ctrl.shutdown)

                ctrl.start()
                self.assertTrue(_wait_until(lambda: ctrl.snapshot().phase == 'connected' and len(created) == 1))
                self.assertEqual(created[0].config['settings']['language'], start_lang)
                self.assertEqual(created[0].config['install_root'], r'C:\Cli\InstallRoot')

                # Live disk reload (same byte length for 'ko' <-> 'en') pushes to running worker without holding _lock
                save_launcher_settings(
                    self.project,
                    LauncherSettings(
                        language=next_lang,
                        verbosity='verbose',
                        auto_attach=True,
                        install_root=r'C:\Disk\OverrideAttempt',
                    ),
                )
                self.assertTrue(ctrl._reload_settings_from_disk_if_changed())
                self.assertEqual(lock_free_in_apply, [True])
                self.assertEqual(ctrl.snapshot().settings.language, next_lang)
                self.assertEqual(ctrl.snapshot().settings.verbosity, 'verbose')
                self.assertEqual(ctrl.snapshot().settings.install_root, r'C:\Cli\InstallRoot')
                self.assertEqual(i18n.get_language_setting(), next_lang)
                self.assertEqual(created[0].applied_settings[-1].language, next_lang)
                self.assertEqual(created[0].applied_settings[-1].verbosity, 'verbose')

                # Pause, overwrite settings on disk while paused (with auto_attach=True), verify pause stays intact
                ctrl.pause_mod()
                self.assertTrue(_wait_until(lambda: ctrl.snapshot().phase == 'paused'))
                save_launcher_settings(
                    self.project,
                    LauncherSettings(
                        language=start_lang,
                        verbosity='quiet',
                        proximity_audio_enabled=False,
                        auto_attach=True,
                        install_root=r'C:\Disk\AnotherOverride',
                    ),
                )
                self.assertTrue(_wait_until(lambda: ctrl.snapshot().settings.language == start_lang))
                time.sleep(0.08)
                self.assertEqual(ctrl.snapshot().phase, 'paused')
                self.assertFalse(ctrl.snapshot().active_or_waiting)
                self.assertEqual(ctrl.snapshot().settings.verbosity, 'quiet')
                self.assertFalse(ctrl.snapshot().settings.proximity_audio_enabled)
                self.assertEqual(ctrl.snapshot().settings.install_root, r'C:\Cli\InstallRoot')
                self.assertEqual(i18n.get_language_setting(), start_lang)
                self.assertEqual(len(created), 1)

                # Resume -> 2nd worker receives fresh disk settings + preserved CLI install_root
                ctrl.start_or_resume()
                self.assertTrue(_wait_until(lambda: len(created) == 2 and ctrl.snapshot().phase == 'connected'))
                self.assertEqual(created[1].config['settings']['language'], start_lang)
                self.assertEqual(created[1].config['settings']['verbosity'], 'quiet')
                self.assertFalse(created[1].config['settings']['proximity_audio_enabled'])
                self.assertEqual(created[1].config['install_root'], r'C:\Cli\InstallRoot')

                # Overwrite disk settings right before reconnect_mod() -> 3rd worker picks it up
                save_launcher_settings(
                    self.project,
                    LauncherSettings(
                        language=next_lang,
                        verbosity='normal',
                        auto_attach=True,
                    ),
                )
                ctrl.reconnect_mod()
                self.assertTrue(_wait_until(lambda: len(created) == 3 and ctrl.snapshot().phase == 'connected'))
                self.assertEqual(created[2].config['settings']['language'], next_lang)
                self.assertEqual(created[2].config['settings']['verbosity'], 'normal')
                self.assertEqual(i18n.get_language_setting(), next_lang)
                ctrl.shutdown()

    def test_external_stop_pauses_without_auto_reattach_and_reloads_settings_ko_and_en(self):
        for start_lang, next_lang in (('ko', 'en'), ('en', 'ko')):
            with self.subTest(start_lang=start_lang, next_lang=next_lang):
                save_launcher_settings(self.project, LauncherSettings(language=start_lang, auto_attach=True))
                created: list[_FakeWorker] = []

                def make_worker(config, *, on_state_change=None):
                    w = _FakeWorker(config, on_state_change=on_state_change, exit_reason='requested')
                    created.append(w)
                    return w

                ctrl = LauncherController(
                    self.project,
                    worker_factory=make_worker,
                    process_finder=lambda _exe: [{'pid': 4242, 'creation': 1, 'path': r'C:\Games\EliteDangerous64.exe'}],
                    preset_status_fn=lambda **_kw: {'active': True, 'ship_preset': 'EliteAccessKeyboard'},
                    speech_factory=lambda: Mock(available=Mock(return_value=True), name='prism'),
                )
                ctrl.POLL_WAIT_SECONDS = 0.03
                self.addCleanup(ctrl.shutdown)

                ctrl.start()
                self.assertTrue(_wait_until(lambda: ctrl.snapshot().phase == 'connected' and len(created) == 1))

                # Simulate CLI `access.py stop` updating disk language before or as worker exits cleanly
                created[0].request_stop()
                self.assertTrue(_wait_until(lambda: ctrl.snapshot().phase == 'paused'))
                time.sleep(0.18)
                snap = ctrl.snapshot()
                self.assertEqual(snap.phase, 'paused')
                self.assertFalse(snap.active_or_waiting)
                self.assertEqual(len(created), 1)
                if start_lang == 'ko':
                    self.assertTrue(any('외부 중지 요청' in line for line in snap.log_lines))
                else:
                    self.assertTrue(any('external stop request' in line for line in snap.log_lines))

                # Disk language change while externally stopped does not trigger auto-reattach,
                # and subsequent start_or_resume() spawns worker #2 with the reloaded language.
                save_launcher_settings(self.project, LauncherSettings(language=next_lang, auto_attach=True))
                self.assertTrue(_wait_until(lambda: ctrl.snapshot().settings.language == next_lang))
                time.sleep(0.08)
                self.assertEqual(len(created), 1)
                self.assertEqual(ctrl.snapshot().phase, 'paused')
                self.assertEqual(i18n.get_language_setting(), next_lang)

                ctrl.start_or_resume()
                self.assertTrue(_wait_until(lambda: len(created) == 2 and ctrl.snapshot().phase == 'connected'))
                self.assertEqual(created[1].config['settings']['language'], next_lang)
                ctrl.shutdown()

    def test_external_active_product_runner_coexistence_avoids_duplicate_worker_ko_and_en(self):
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                save_launcher_settings(self.project, LauncherSettings(language=lang, auto_attach=True))
                created: list[_FakeWorker] = []

                def make_worker(config, *, on_state_change=None):
                    w = _FakeWorker(config, on_state_change=on_state_change)
                    created.append(w)
                    return w

                ext_pid = os.getpid() + 5000
                ext_state_box = {
                    'state': {
                        'mode': 'product',
                        'running': True,
                        'phase': 'product_observing',
                        'session_id': f'ext-session-{lang}',
                        'runner': {'pid': ext_pid, 'creation': 99},
                        'game': {'pid': 4242, 'creation': 1},
                        'build_id': 'ed5a8f8cd10f9a80' * 4,
                        'nvda': 'available',
                        'speech_backend': 'prism',
                    },
                }

                with patch(
                    'elite_access.launcher_controller.runtime_manager.read_state',
                    side_effect=lambda _proj: dict(ext_state_box['state']),
                ):
                    ctrl = LauncherController(
                        self.project,
                        worker_factory=make_worker,
                        process_finder=lambda _exe: [{'pid': 4242, 'creation': 1, 'path': r'C:\Games\EliteDangerous64.exe'}],
                        preset_status_fn=lambda **_kw: {'active': True, 'ship_preset': 'EliteAccessKeyboard'},
                        speech_factory=lambda: Mock(available=Mock(return_value=True), name='prism'),
                    )
                    ctrl.POLL_WAIT_SECONDS = 0.03
                    self.addCleanup(ctrl.shutdown)

                    ctrl.start()
                    self.assertTrue(_wait_until(
                        lambda: ctrl.snapshot().phase == 'connected'
                        and ctrl.snapshot().attach_mode == 'external_runner',
                    ))
                    # Multiple poll cycles must NOT spawn a duplicate worker or spam logs
                    time.sleep(0.15)
                    snap = ctrl.snapshot()
                    self.assertEqual(len(created), 0)
                    self.assertIsNone(ctrl._worker)
                    self.assertTrue(snap.active_or_waiting)
                    self.assertEqual(snap.attach_mode, 'external_runner')
                    if lang == 'ko':
                        sync_logs = [l for l in snap.log_lines if '외부 접근성 실행기' in l]
                        self.assertIn('외부 접근성 실행기 연결됨', snap.status_text)
                    else:
                        sync_logs = [l for l in snap.log_lines if 'External accessibility runner' in l]
                        self.assertIn('external accessibility runner active', snap.status_text)
                    self.assertEqual(len(sync_logs), 1)

                    # Pausing while observing an external runner clears stale external_runner attach_mode
                    ctrl.pause_mod()
                    self.assertTrue(_wait_until(
                        lambda: ctrl.snapshot().phase == 'paused'
                        and ctrl.snapshot().attach_mode is None,
                    ))
                    self.assertFalse(ctrl.snapshot().active_or_waiting)
                    ctrl.start_or_resume()
                    self.assertTrue(_wait_until(
                        lambda: ctrl.snapshot().phase == 'connected'
                        and ctrl.snapshot().attach_mode == 'external_runner',
                    ))

                    # Once external runner ends, controller cleanly attaches an in-process worker
                    ext_state_box['state'] = {
                        'mode': 'product',
                        'running': False,
                        'phase': 'closed',
                        'session_id': f'ext-session-{lang}',
                        'runner': {'pid': ext_pid, 'creation': 99},
                    }
                    self.assertTrue(_wait_until(
                        lambda: len(created) == 1
                        and ctrl.snapshot().phase == 'connected'
                        and ctrl.snapshot().attach_mode == 'attached_readonly',
                    ))
                    ctrl.shutdown()

    def test_external_product_runner_state_filters_non_matching_states(self):
        ctrl = LauncherController(
            self.project,
            process_finder=lambda _exe: [],
            preset_status_fn=lambda **_kw: {'active': False, 'ship_preset': 'KeyboardMouseOnly'},
        )
        self.addCleanup(ctrl.shutdown)
        ext_pid = os.getpid() + 5000
        non_matching = [
            {'phase': 'idle', 'running': False},
            {'mode': 'research', 'running': True, 'phase': 'observing', 'runner': {'pid': ext_pid}},
            {'mode': 'product', 'running': False, 'phase': 'product_observing', 'runner': {'pid': ext_pid}},
            {'mode': 'product', 'running': True, 'phase': 'closed', 'runner': {'pid': ext_pid}},
            {'mode': 'product', 'running': True, 'phase': 'failed', 'runner': {'pid': ext_pid}},
            {'mode': 'product', 'running': True, 'phase': 'interrupted', 'runner': {'pid': ext_pid}},
            {'mode': 'product', 'running': True, 'phase': 'product_observing', 'runner': {'pid': os.getpid()}},
            {'mode': 'product', 'running': True, 'phase': 'product_observing', 'runner': None},
        ]
        for candidate in non_matching:
            with self.subTest(candidate=candidate):
                with patch(
                    'elite_access.launcher_controller.runtime_manager.read_state',
                    return_value=candidate,
                ):
                    self.assertIsNone(ctrl._external_product_runner_state())

    def test_external_runner_phase_mapping_accurate_without_spawning_duplicate_ko_and_en(self):
        expected_map = [
            ('waiting_for_game', 'waiting_for_game', True),
            ('launching', 'launching_game', True),
            ('preflight', 'connecting', True),
            ('product_starting', 'connecting', True),
            ('product_observing', 'connected', True),
            ('product_stopped', 'paused', False),
            ('product_recovery_required', 'stopping', False),
        ]
        for lang in ('ko', 'en'):
            for ext_phase, expected_ctrl_phase, expected_active in expected_map:
                with self.subTest(lang=lang, ext_phase=ext_phase):
                    save_launcher_settings(self.project, LauncherSettings(language=lang, auto_attach=True))
                    created: list[_FakeWorker] = []
                    ext_pid = os.getpid() + 6000
                    ext_state = {
                        'mode': 'product',
                        'running': True,
                        'phase': ext_phase,
                        'session_id': f'ext-{lang}-{ext_phase}',
                        'runner': {'pid': ext_pid, 'creation': 77},
                    }
                    with patch(
                        'elite_access.launcher_controller.runtime_manager.read_state',
                        return_value=ext_state,
                    ):
                        ctrl = LauncherController(
                            self.project,
                            worker_factory=lambda cfg, *, on_state_change=None: created.append(
                                _FakeWorker(cfg, on_state_change=on_state_change)
                            ) or created[-1],
                            process_finder=lambda _exe: [],
                            preset_status_fn=lambda **_kw: {'active': False, 'ship_preset': 'KeyboardMouseOnly'},
                        )
                        ctrl.POLL_WAIT_SECONDS = 0.03
                        self.addCleanup(ctrl.shutdown)
                        ctrl.start()
                        self.assertTrue(_wait_until(
                            lambda: ctrl.snapshot().phase == expected_ctrl_phase
                            and ctrl.snapshot().attach_mode == 'external_runner',
                        ))
                        snap = ctrl.snapshot()
                        self.assertEqual(snap.active_or_waiting, expected_active)
                        self.assertEqual(len(created), 0)
                        ctrl.shutdown()

    def test_update_setting_revision_prevents_stale_concurrent_disk_reload_revert(self):
        save_launcher_settings(self.project, LauncherSettings(language='ko', verbosity='quiet', auto_attach=False))
        ctrl = LauncherController(
            self.project,
            process_finder=lambda _exe: [],
            preset_status_fn=lambda **_kw: {'active': False, 'ship_preset': 'KeyboardMouseOnly'},
        )
        self.addCleanup(ctrl.shutdown)

        entered_read = threading.Event()
        release_read = threading.Event()
        stale_settings = LauncherSettings(language='ko', verbosity='normal', auto_attach=False)

        def slow_stale_read(*_args, **_kwargs):
            entered_read.set()
            self.assertTrue(release_read.wait(2.0))
            return True, 'stale-sha256-digest', stale_settings

        reload_results: list[bool] = []
        with patch('elite_access.launcher_controller.load_settings_if_changed', side_effect=slow_stale_read):
            t = threading.Thread(
                target=lambda: reload_results.append(ctrl._reload_settings_from_disk_if_changed(notify=False)),
                daemon=True,
            )
            t.start()
            self.assertTrue(entered_read.wait(2.0))
            ctrl.update_setting(language='en', verbosity='verbose')
            release_read.set()
            t.join(timeout=2.0)

        self.assertEqual(reload_results, [False])
        snap = ctrl.snapshot()
        self.assertEqual(snap.settings.language, 'en')
        self.assertEqual(snap.settings.verbosity, 'verbose')
        self.assertEqual(i18n.get_language_setting(), 'en')


if __name__ == '__main__':
    unittest.main()
