"""Headless wxPython GUI smoke tests for the window-only NVDA launcher frame."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

import wx

from elite_access import i18n
from elite_access.launcher_controller import LauncherController
from elite_access.launcher_settings import (
    LauncherSettings,
    VALID_AUDIO_VOLUMES,
    VALID_LANGUAGES,
    load_launcher_settings,
    save_launcher_settings,
)
from elite_access.launcher_window import (
    LauncherFrame,
    ShortcutHelpDialog,
    WINDOW_TITLES,
    WINDOW_TITLE_EN,
    WINDOW_TITLE_KO,
    _activate_existing_window,
    window_title,
)


def _extract_mnemonic(label: str) -> str | None:
    match = re.search(r'(?<!&)&([A-Za-z0-9])', label)
    return match.group(1).upper() if match else None


class LauncherWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = wx.App.Get() or wx.App(False)

    def setUp(self):
        self._prev_lang = i18n.get_language_setting()
        self.addCleanup(i18n.set_language, self._prev_lang)
        # The real helpers take keyboard focus and stop other programs from coming to the front.
        for name in ('_force_foreground_hwnd', '_lock_foreground_window'):
            stub = patch(f'elite_access.launcher_tabs.{name}', return_value=True)
            stub.start()
            self.addCleanup(stub.stop)
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.project = Path(self.td.name)
        save_launcher_settings(self.project, LauncherSettings(auto_attach=False, language='ko'))
        self.fake_speech = Mock(available=Mock(return_value=True), name='prism')
        self.controller = LauncherController(
            self.project,
            process_finder=lambda _exe: [],
            speech_factory=lambda: self.fake_speech,
            preset_status_fn=lambda **_kw: {'active': False, 'ship_preset': 'KeyboardMouseOnly'},
            preset_apply_fn=lambda **_kw: {'active': True, 'ship_preset': 'EliteAccessKeyboard'},
            preset_restore_fn=lambda **_kw: {'active': False, 'ship_preset': 'KeyboardMouseOnly'},
        )
        self.addCleanup(self.controller.shutdown)

    def _assert_unique_mnemonics(self, frame: LauncherFrame) -> None:
        controls = [
            frame.btn_toggle,
            frame.btn_reconnect,
            frame.btn_restart,
            frame.btn_exit,
            frame.lbl_verbosity,
            frame.lbl_language,
            frame.lbl_audio_volume,
            frame.chk_horizon,
            frame.chk_proximity,
            frame.chk_post_jump,
            frame.chk_mining_sonar,
            frame.chk_auto_attach,
            frame.chk_eddn,
            frame.chk_auto_check_updates,
            frame.btn_preset_apply,
            frame.btn_preset_restore,
            frame.btn_speech_test,
            frame.btn_help,
            frame.btn_check_update,
        ]
        seen: dict[str, str] = {}
        for ctrl in controls:
            label = ctrl.GetLabel()
            mnemonic = _extract_mnemonic(label)
            self.assertIsNotNone(mnemonic, f'Missing mnemonic in label: {label!r}')
            assert mnemonic is not None
            self.assertNotIn(
                mnemonic,
                seen,
                f'Duplicate mnemonic &{mnemonic}: {label!r} conflicts with {seen.get(mnemonic)!r}',
            )
            seen[mnemonic] = label

    def test_window_only_frame_exposes_accessible_controls_and_persists_settings(self):
        with i18n.use_language('ko'):
            frame = LauncherFrame(self.controller, auto_start=False)
            try:
                self.assertEqual(frame.GetTitle(), WINDOW_TITLE_KO)
                self.assertEqual(window_title(), WINDOW_TITLE_KO)
                self.assertEqual(frame.notebook.GetPageCount(), 4)
                self.assertEqual(
                    [frame.notebook.GetPageText(i) for i in range(4)],
                    ['모드', '엘리트 런처', '런처 설정', 'GalNet / 뉴스'],
                )
                # Game not running -> opens on Elite Launcher tab with unified Steam launcher gate
                self.assertEqual(frame.notebook.GetSelection(), frame.launcher_tabs.controls_page_index)
                self.assertEqual(frame.btn_launch_game.GetLabel(), '엘리트 런처 열기 - Steam(&P)')
                # Window-only: no TaskBarIcon attribute anywhere on frame
                self.assertFalse(hasattr(frame, 'tray_icon'))
                self.assertEqual(frame.status_ctrl.GetName(), '현재 상태')
                self.assertEqual(frame.choice_verbosity.GetName(), '안내량')
                self.assertEqual(frame.choice_language.GetName(), '언어')
                self.assertEqual(frame.choice_language.GetItems(), ['자동 (Windows)', '한국어', 'English'])
                self.assertEqual(frame.choice_audio_volume.GetName(), '오디오 비콘 음량')
                self.assertEqual(frame.choice_audio_volume.GetSelection(), VALID_AUDIO_VOLUMES.index(100))
                self.assertEqual(frame.log_ctrl.GetName(), '최근 활동 로그')
                self.assertIn('모드 상태:', frame.status_ctrl.GetValue())
                self._assert_unique_mnemonics(frame)

                # Change verbosity and audio volume via wx.Choice events
                frame.choice_verbosity.SetSelection(2)  # verbose
                frame._on_verbosity_changed(wx.CommandEvent(wx.wxEVT_CHOICE))
                self.assertEqual(load_launcher_settings(self.project).verbosity, 'verbose')
                frame.choice_audio_volume.SetSelection(VALID_AUDIO_VOLUMES.index(40))
                frame._on_audio_volume_changed(wx.CommandEvent(wx.wxEVT_CHOICE))
                self.assertEqual(load_launcher_settings(self.project).audio_volume_percent, 40)

                # Toggle checkboxes
                self.assertTrue(frame.chk_proximity.GetValue())
                self.assertFalse(frame.chk_mining_sonar.GetValue())
                self.assertFalse(frame.chk_eddn.GetValue())
                self.assertTrue(frame.chk_auto_check_updates.GetValue())
                frame.chk_horizon.SetValue(False)
                frame.chk_proximity.SetValue(False)
                frame.chk_post_jump.SetValue(False)
                frame.chk_mining_sonar.SetValue(True)
                frame.chk_auto_attach.SetValue(True)
                frame.chk_eddn.SetValue(True)
                frame.chk_auto_check_updates.SetValue(False)
                frame._on_checkbox_changed(wx.CommandEvent(wx.wxEVT_CHECKBOX))
                saved = load_launcher_settings(self.project)
                self.assertFalse(saved.horizon_beacon_enabled)
                self.assertFalse(saved.proximity_audio_enabled)
                self.assertFalse(saved.post_jump_avoidance_enabled)
                self.assertTrue(saved.mining_sonar_enabled)
                self.assertTrue(saved.auto_attach)
                self.assertTrue(saved.eddn_enabled)
                self.assertFalse(saved.auto_check_updates)

                # Trigger speech test & preset buttons
                frame._on_speech_test(wx.CommandEvent(wx.wxEVT_BUTTON))
                self.fake_speech.speak.assert_called()
                frame._on_preset_apply(wx.CommandEvent(wx.wxEVT_BUTTON))
                self.assertTrue(self.controller.snapshot().preset_active)
                frame._on_preset_restore(wx.CommandEvent(wx.wxEVT_BUTTON))
                self.assertFalse(self.controller.snapshot().preset_active)

                # Shortcut help dialog constructs cleanly with accessible text control
                dlg = ShortcutHelpDialog(frame, self.controller.shortcut_help_text())
                try:
                    self.assertEqual(dlg.GetTitle(), '단축키 도움말')
                    self.assertEqual(dlg.text_ctrl.GetName(), '단축키 도움말 내용')
                    self.assertEqual(dlg.close_btn.GetLabel(), '닫기(&C)')
                    self.assertIn('왼쪽 Alt + P', dlg.text_ctrl.GetValue())
                    self.assertIn('왼쪽 Alt + B', dlg.text_ctrl.GetValue())
                finally:
                    dlg.Destroy()
            finally:
                frame.Close()
                self._app.ProcessPendingEvents()

    def test_live_language_switch_ko_to_en_and_back_refreshes_entire_frame(self):
        frame = LauncherFrame(self.controller, auto_start=False)
        try:
            self.assertEqual(frame.GetTitle(), WINDOW_TITLE_KO)
            self.assertEqual(frame.choice_language.GetSelection(), VALID_LANGUAGES.index('ko'))
            self.assertEqual(frame.btn_toggle.GetLabel(), '안내 시작(&S)')
            self._assert_unique_mnemonics(frame)

            # Switch to English via the Language selector control
            frame.choice_language.SetSelection(VALID_LANGUAGES.index('en'))
            frame._on_language_changed(wx.CommandEvent(wx.wxEVT_CHOICE))
            self._app.ProcessPendingEvents()

            self.assertEqual(i18n.current_language(), 'en')
            self.assertEqual(load_launcher_settings(self.project).language, 'en')
            self.assertEqual(frame.GetTitle(), WINDOW_TITLE_EN)
            self.assertEqual(frame.status_box.GetLabel(), 'Current Status')
            self.assertEqual(frame.ctrl_box.GetLabel(), 'Mod Controls')
            self.assertEqual(frame.settings_box.GetLabel(), 'Accessibility Settings')
            self.assertEqual(frame.tools_box.GetLabel(), 'Tools & Keyboard Preset')
            self.assertEqual(frame.log_box.GetLabel(), 'Recent Activity Log')
            self.assertEqual(frame.btn_toggle.GetLabel(), '&Start Guidance')
            self.assertIn('&EDDN', frame.chk_eddn.GetLabel())
            self.assertEqual(frame.btn_reconnect.GetLabel(), '&Reconnect Mod')
            self.assertEqual(frame.btn_launch_game.GetLabel(), 'Open Elite Launcher - Steam (&P)')
            self.assertEqual(
                [frame.notebook.GetPageText(i) for i in range(4)],
                ['Mod', 'Elite Launcher', 'Launcher Settings', 'GalNet & News'],
            )
            self.assertEqual(frame.btn_restart.GetLabel(), 'Restart &Launcher')
            self.assertEqual(frame.btn_exit.GetLabel(), 'E&xit (Keep Game)')
            self.assertEqual(frame.choice_verbosity.GetItems(), ['Quiet', 'Normal', 'Verbose'])
            self.assertEqual(frame.choice_verbosity.GetName(), 'Verbosity')
            self.assertEqual(frame.choice_language.GetItems(), ['Auto (Windows)', 'Korean', 'English'])
            self.assertEqual(frame.choice_language.GetName(), 'Mod Language')
            self.assertEqual(frame.choice_language.GetSelection(), VALID_LANGUAGES.index('en'))
            self.assertEqual(frame.choice_audio_volume.GetName(), 'Audio Beacon Volume')
            self.assertEqual(frame.choice_audio_volume.GetItems()[-1], '100% (Default)')
            self.assertEqual(frame.status_ctrl.GetName(), 'Current Status')
            self.assertEqual(frame.log_ctrl.GetName(), 'Recent Activity Log')
            self.assertEqual(frame.chk_proximity.GetLabel(), 'Enable Pr&oximity Audio Alerts')
            self.assertIn('Mod status:', frame.status_ctrl.GetValue())
            self.assertIn('Language: English', frame.status_ctrl.GetValue())
            self._assert_unique_mnemonics(frame)

            # Active/waiting snapshot updates toggle button label to English Pause mnemonic
            active_snap = replace(self.controller.snapshot(), active_or_waiting=True)
            frame.apply_snapshot(active_snap)
            self.assertEqual(frame.btn_toggle.GetLabel(), '&Pause Guidance')
            self._assert_unique_mnemonics(frame)

            # ShortcutHelpDialog renders in English while English is active
            dlg_en = ShortcutHelpDialog(frame, self.controller.shortcut_help_text())
            try:
                self.assertEqual(dlg_en.GetTitle(), 'Shortcut Help')
                self.assertEqual(dlg_en.text_ctrl.GetName(), 'Shortcut help content')
                self.assertEqual(dlg_en.close_btn.GetLabel(), '&Close')
                self.assertIn('Left Alt + P', dlg_en.text_ctrl.GetValue())
                self.assertIn('Left Alt + B', dlg_en.text_ctrl.GetValue())
            finally:
                dlg_en.Destroy()

            # Switch back to Korean live
            frame.choice_language.SetSelection(VALID_LANGUAGES.index('ko'))
            frame._on_language_changed(wx.CommandEvent(wx.wxEVT_CHOICE))
            self._app.ProcessPendingEvents()

            self.assertEqual(i18n.current_language(), 'ko')
            self.assertEqual(load_launcher_settings(self.project).language, 'ko')
            self.assertEqual(frame.GetTitle(), WINDOW_TITLE_KO)
            self.assertEqual(frame.btn_toggle.GetLabel(), '안내 시작(&S)')
            self.assertEqual(frame.choice_language.GetItems(), ['자동 (Windows)', '한국어', 'English'])
            self.assertEqual(frame.choice_language.GetSelection(), VALID_LANGUAGES.index('ko'))
            self.assertIn('모드 상태:', frame.status_ctrl.GetValue())
            self._assert_unique_mnemonics(frame)
        finally:
            frame.Close()
            self._app.ProcessPendingEvents()

    def test_activate_existing_window_searches_all_localized_titles(self):
        fake_user32 = MagicMock()
        # Simulate an already-running window whose title is in English
        fake_user32.FindWindowW.side_effect = lambda _cls, title: 0xBEEF if title == WINDOW_TITLE_EN else 0
        with patch('elite_access.launcher_window.os.name', 'nt'), \
             patch('elite_access.launcher_window.ctypes.WinDLL', return_value=fake_user32):
            self.assertTrue(_activate_existing_window())
        searched = [call.args[1] for call in fake_user32.FindWindowW.call_args_list]
        self.assertEqual(searched, list(WINDOW_TITLES))
        fake_user32.ShowWindow.assert_called_once_with(0xBEEF, 9)
        fake_user32.SetForegroundWindow.assert_called_once_with(0xBEEF)

        # Returns False when no localized title matches
        fake_user32.reset_mock()
        fake_user32.FindWindowW.side_effect = None
        fake_user32.FindWindowW.return_value = 0
        with patch('elite_access.launcher_window.os.name', 'nt'), \
             patch('elite_access.launcher_window.ctypes.WinDLL', return_value=fake_user32):
            self.assertFalse(_activate_existing_window())
        fake_user32.ShowWindow.assert_not_called()

    def test_update_check_focus_guard_uac_cancel_and_result_file_handling(self):
        import json
        from elite_access.updater import (
            InstalledBuild,
            RemoteRelease,
            StagedUpdate,
            UpdateApplyLaunchResult,
            UpdateCheckResult,
        )
        from elite_access.updater_dialog import UpdateDialog

        installed = InstalledBuild(
            version='1.0.0-beta.2', tag='v1.0.0-beta.2', git_commit='aaa',
            built_at_utc='2026-12-17T00:00:00Z', content_sha256='1' * 64,
            zip_sha256='2' * 64, collector_sha256=None, desktop_helper_sha256=None,
            managed_entries=('access_gui.py',), is_portable=True, is_git_checkout=False,
        )
        remote = RemoteRelease(
            tag='v1.0.0-beta.3', version='1.0.0-beta.3', name='v1.0.0-beta.3',
            body='Performance fixes', html_url='https://github.com/sheldon-im/elite-dangerous-access/releases/tag/v1.0.0-beta.3',
            published_at_utc='2026-12-18T00:00:00Z',
            zip_name='EliteDangerousAccess-v1.0.0-beta.3-win64-portable.zip',
            zip_url='https://github.com/sheldon-im/elite-dangerous-access/releases/download/v1.0.0-beta.3/EliteDangerousAccess-v1.0.0-beta.3-win64-portable.zip',
            zip_size=1234, zip_updated_at_utc='2026-12-18T00:00:00Z',
            api_zip_sha256='3' * 64, sha256sums_url=None, manifest_url=None,
        )
        avail = UpdateCheckResult('update_available', installed, remote, 'newer_semver', None, True, False)

        # Updating another setting (verbosity) must preserve auto_check_updates=False.
        self.controller.update_setting(auto_check_updates=False)
        self.controller.update_setting(verbosity='quiet')
        self.assertFalse(load_launcher_settings(self.project).auto_check_updates)

        # Temp update result file is consumed and logged; outside-temp file is ignored/not deleted.
        fake_temp = self.project / 'isolated_temp'
        fake_temp.mkdir()
        outside_file = self.project / 'keep-me.json'
        outside_file.write_text('{"ok": true}', encoding='utf-8')
        with patch('elite_access.updater_dialog.tempfile.gettempdir', return_value=str(fake_temp)):
            frame_out = LauncherFrame(self.controller, auto_start=False, update_result_file=outside_file)
            try:
                self.assertTrue(outside_file.is_file())
            finally:
                frame_out.Close()
                self._app.ProcessPendingEvents()

        staging_dir = Path(tempfile.mkdtemp(prefix='eda-update-test-'))
        done_file = staging_dir / 'update-done.json'
        done_file.write_text(json.dumps({'ok': True, 'version': '1.0.0-beta.3', 'is_hotfix': False, 'staging_root': str(staging_dir)}), encoding='utf-8')
        with i18n.use_language('en'):
            frame = LauncherFrame(self.controller, auto_start=False, update_result_file=done_file)
            try:
                self.assertFalse(done_file.exists())
                self.assertFalse(staging_dir.exists())
                self.assertIn('1.0.0-beta.3', '\n'.join(self.controller.snapshot().log_lines))

                # Auto-check when unfocused MUST NOT pop UpdateDialog.
                with patch.object(frame, '_is_foreground_for_update_prompt', return_value=False), \
                     patch.object(frame, '_open_update_dialog') as open_dlg:
                    frame._on_update_check_done(avail, manual=False)
                open_dlg.assert_not_called()
                self.assertIn('1.0.0-beta.3', frame.btn_check_update.GetLabel())
                self.assertIn('1.0.0-beta.3', frame.status_ctrl.GetValue())

                # Auto-check when foreground BUT game is running MUST NOT pop UpdateDialog.
                with patch.object(frame, '_is_foreground_for_update_prompt', return_value=True), \
                     patch.object(self.controller, 'snapshot', return_value=replace(self.controller.snapshot(), game_detected=True)), \
                     patch.object(frame, '_open_update_dialog') as open_dlg:
                    frame._on_update_check_done(avail, manual=False)
                open_dlg.assert_not_called()

                # Auto-check when foreground BUT game is currently launching MUST NOT pop UpdateDialog.
                with patch.object(frame, '_is_foreground_for_update_prompt', return_value=True), \
                     patch.object(self.controller, 'snapshot', return_value=replace(self.controller.snapshot(), game_detected=False, phase='launching_game')), \
                     patch.object(frame, '_open_update_dialog') as open_dlg:
                    frame._on_update_check_done(avail, manual=False)
                open_dlg.assert_not_called()

                # Auto-check when foreground AND game not running opens UpdateDialog.
                with patch.object(frame, '_is_foreground_for_update_prompt', return_value=True), \
                     patch.object(frame, '_open_update_dialog') as open_dlg:
                    frame._on_update_check_done(avail, manual=False)
                open_dlg.assert_called_once_with(avail)

                # UpdateDialog renders cleanly for both applicable and dev/non-portable results.
                dlg = UpdateDialog(frame, avail, game_running=True, needs_uac=True)
                try:
                    self.assertTrue(dlg.btn_update.IsEnabled())
                    self.assertIn('UAC', dlg.summary_ctrl.GetValue())
                    self.assertIn('Performance fixes', dlg.notes_ctrl.GetValue())
                finally:
                    dlg.Destroy()

                dev_res = UpdateCheckResult('update_available', replace(installed, is_portable=False, is_git_checkout=True), remote, 'newer_semver', None, False, False)
                dev_dlg = UpdateDialog(frame, dev_res)
                try:
                    self.assertFalse(dev_dlg.btn_update.IsEnabled())
                    self.assertIn('git pull', dev_dlg.summary_ctrl.GetValue())
                finally:
                    dev_dlg.Destroy()

                # UAC cancellation keeps launcher open and removes staged temp dir.
                uac_stage = Path(tempfile.mkdtemp(prefix='eda-update-uac-'))
                staged = StagedUpdate(uac_stage, uac_stage, uac_stage / 'a.zip', uac_stage / 'p.exe', uac_stage / 's.py',
                                      uac_stage / 'd.json', uac_stage / 'r.json', remote, '3' * 64, '4' * 64, False, False)
                frame._launch_applier_fn = Mock(return_value=UpdateApplyLaunchResult(False, True, True, 'cancelled'))
                with patch('elite_access.launcher_window.prompt_uac_confirmation', return_value=True), \
                     patch('elite_access.launcher_window.wx.MessageBox'):
                    ok = frame._apply_staged_update(staged, needs_uac=True)
                self.assertFalse(ok)
                self.assertFalse(frame._closing)
                self.assertFalse(uac_stage.exists())

                # UpdateDialog focus transitions, Escape cancel, modal notices, layout, and closed cleanup.
                logs: list[str] = []
                notices: list[str] = []
                dlg2 = UpdateDialog(frame, avail, on_log=logs.append, on_notice=notices.append)
                try:
                    with patch.object(dlg2.btn_cancel, 'SetFocus', side_effect=lambda: self.assertTrue(dlg2.btn_update.IsEnabled())) as cancel_focus, \
                         patch.object(dlg2._panel, 'Layout') as panel_layout:
                        dlg2._set_downloading(True)
                    cancel_focus.assert_called_once()
                    panel_layout.assert_called()
                    self.assertTrue(dlg2.btn_cancel.IsShown() and dlg2.btn_cancel.IsEnabled())
                    self.assertFalse(dlg2.btn_update.IsEnabled())
                    self.assertFalse(dlg2.btn_later.IsShown())
                    self.assertEqual(dlg2.GetEscapeId(), dlg2.btn_cancel.GetId())

                    esc_evt = wx.KeyEvent(wx.wxEVT_CHAR_HOOK)
                    esc_evt.SetKeyCode(wx.WXK_ESCAPE)
                    with patch('elite_access.updater_dialog.wx.Window.FindFocus', return_value=dlg2.btn_cancel), \
                         patch.object(dlg2.summary_ctrl, 'SetFocus') as summary_focus, \
                         patch.object(esc_evt, 'Skip') as skip_fn:
                        dlg2._on_char_hook(esc_evt)
                        dlg2._on_char_hook(esc_evt)
                    skip_fn.assert_not_called()
                    summary_focus.assert_called_once()
                    self.assertTrue(dlg2._cancel_event.is_set())
                    self.assertFalse(dlg2.btn_cancel.IsEnabled())
                    self.assertEqual(len(notices), 1)
                    self.assertIn('Cancelling', dlg2.progress_label.GetLabel())

                    with patch.object(dlg2.btn_update, 'SetFocus') as update_focus, \
                         patch.object(dlg2._panel, 'Layout') as panel_layout2, \
                         patch('elite_access.updater_dialog.wx.MessageBox') as msg_box:
                        dlg2._on_cancelled()
                    update_focus.assert_called_once()
                    panel_layout2.assert_called()
                    self.assertEqual(dlg2.GetEscapeId(), wx.ID_CANCEL)
                    self.assertTrue(dlg2.btn_update.IsEnabled() and dlg2.btn_later.IsShown())
                    self.assertFalse(dlg2.btn_cancel.IsShown())
                    self.assertTrue(any('cancelled' in m.lower() for m in logs))
                    msg_box.assert_called_once()
                    self.assertTrue(bool(msg_box.call_args.args[2] & wx.ICON_INFORMATION))

                    # _on_later while downloading delegates to _on_cancel_download.
                    dlg2._cancel_event.clear()
                    dlg2._set_downloading(True)
                    dlg2._on_later()
                    self.assertTrue(dlg2._cancel_event.is_set())
                    self.assertFalse(dlg2.btn_cancel.IsEnabled())
                    self.assertEqual(len(notices), 2)
                    # Late queued progress callback must not overwrite 'Cancelling...'
                    dlg2._on_progress(50, 100)
                    self.assertIn('Cancelling', dlg2.progress_label.GetLabel())

                    with patch.object(dlg2.btn_update, 'SetFocus') as update_focus2, \
                         patch('elite_access.updater_dialog.wx.MessageBox') as msg_box2:
                        dlg2._on_failed('disk full')
                    self.assertTrue(dlg2.download_failed)
                    update_focus2.assert_called_once()
                    msg_box2.assert_called_once()
                    self.assertIn('disk full', msg_box2.call_args.args[0])
                    self.assertTrue(bool(msg_box2.call_args.args[2] & wx.ICON_ERROR))

                    # _on_staged after dialog closed deletes staging_root immediately.
                    late_stage = Path(tempfile.mkdtemp(prefix='eda-update-late-'))
                    late_staged = StagedUpdate(late_stage, late_stage, late_stage / 'a.zip', late_stage / 'p.exe', late_stage / 's.py',
                                               late_stage / 'd.json', late_stage / 'r.json', remote, '3' * 64, '4' * 64, False, False)
                    dlg2._closed = True
                    dlg2._on_staged(late_staged)
                    self.assertFalse(late_stage.exists())

                    # _run_download cleans up staging_root if scheduling _on_staged fails.
                    unsched_stage = Path(tempfile.mkdtemp(prefix='eda-update-unsched-'))
                    unsched_staged = StagedUpdate(unsched_stage, unsched_stage, unsched_stage / 'a.zip', unsched_stage / 'p.exe', unsched_stage / 's.py',
                                                  unsched_stage / 'd.json', unsched_stage / 'r.json', remote, '3' * 64, '4' * 64, False, False)
                    dlg2._closed = False
                    dlg2._cancel_event.clear()
                    dlg2._download_fn = Mock(return_value=unsched_staged)
                    with patch.object(dlg2, '_safe_call_after', return_value=False):
                        dlg2._run_download()
                    self.assertFalse(unsched_stage.exists())

                    # Late cancel before _on_staged deletes staging_root, keeps staged_update=None, routes to _on_cancelled.
                    lc_stage = Path(tempfile.mkdtemp(prefix='eda-update-lc-'))
                    lc_staged = StagedUpdate(lc_stage, lc_stage, lc_stage / 'a.zip', lc_stage / 'p.exe', lc_stage / 's.py',
                                             lc_stage / 'd.json', lc_stage / 'r.json', remote, '3' * 64, '4' * 64, False, False)
                    dlg2.staged_update = None
                    dlg2._cancel_event.set()
                    with patch.object(dlg2, 'EndModal') as end_modal, \
                         patch.object(dlg2, '_on_cancelled') as on_cancelled:
                        dlg2._on_staged(lc_staged)
                    self.assertFalse(lc_stage.exists())
                    self.assertIsNone(dlg2.staged_update)
                    end_modal.assert_not_called()
                    on_cancelled.assert_called_once()

                    # Late cancel right as _download_fn returns in _run_download cleans up and schedules _on_cancelled.
                    lcr_stage = Path(tempfile.mkdtemp(prefix='eda-update-lcr-'))
                    lcr_staged = StagedUpdate(lcr_stage, lcr_stage, lcr_stage / 'a.zip', lcr_stage / 'p.exe', lcr_stage / 's.py',
                                              lcr_stage / 'd.json', lcr_stage / 'r.json', remote, '3' * 64, '4' * 64, False, False)
                    dlg2._download_fn = Mock(return_value=lcr_staged)
                    dlg2._cancel_event.set()
                    scheduled: list = []
                    with patch.object(dlg2, '_safe_call_after', side_effect=lambda fn, *a: (scheduled.append(fn), True)[1]):
                        dlg2._run_download()
                    self.assertFalse(lcr_stage.exists())
                    self.assertEqual(scheduled, [dlg2._on_cancelled])
                finally:
                    dlg2.Destroy()

                # _open_update_dialog passes on_notice and cleans up staged dir when closing or cancelled.
                drop_stage = Path(tempfile.mkdtemp(prefix='eda-update-drop-'))
                drop_staged = StagedUpdate(drop_stage, drop_stage, drop_stage / 'a.zip', drop_stage / 'p.exe', drop_stage / 's.py',
                                           drop_stage / 'd.json', drop_stage / 'r.json', remote, '3' * 64, '4' * 64, False, False)
                fake_dlg = Mock()
                fake_dlg.ShowModal.return_value = wx.ID_CANCEL
                fake_dlg.staged_update = drop_staged
                fake_dlg.download_failed = False
                frame._latest_update_result = avail
                with patch('elite_access.launcher_window.UpdateDialog', return_value=fake_dlg) as dlg_cls:
                    frame._open_update_dialog(avail)
                self.assertEqual(dlg_cls.call_args.kwargs['on_notice'], frame.controller._speak_notice)
                self.assertFalse(drop_stage.exists())
                self.assertIs(frame._latest_update_result, avail)

                # Download failure clears stale cached update so next click runs a fresh check.
                fake_fail_dlg = Mock()
                fake_fail_dlg.ShowModal.return_value = wx.ID_CANCEL
                fake_fail_dlg.staged_update = None
                fake_fail_dlg.download_failed = True
                frame._latest_update_result = avail
                frame._update_banner_text = 'Update: stale'
                with patch('elite_access.launcher_window.UpdateDialog', return_value=fake_fail_dlg):
                    frame._open_update_dialog(avail)
                self.assertIsNone(frame._latest_update_result)
                self.assertEqual(frame._update_banner_text, '')
                self.assertEqual(frame.btn_check_update.GetLabel(), 'Check for Updates (&G)')

                # Non-cancel applier launch failure also clears stale cached update.
                err_stage = Path(tempfile.mkdtemp(prefix='eda-update-err-'))
                err_staged = StagedUpdate(err_stage, err_stage, err_stage / 'a.zip', err_stage / 'p.exe', err_stage / 's.py',
                                          err_stage / 'd.json', err_stage / 'r.json', remote, '3' * 64, '4' * 64, False, False)
                frame._latest_update_result = avail
                frame._launch_applier_fn = Mock(return_value=UpdateApplyLaunchResult(False, False, True, 'error 5'))
                with patch('elite_access.launcher_window.prompt_uac_confirmation', return_value=True), \
                     patch('elite_access.launcher_window.wx.MessageBox'):
                    ok_err = frame._apply_staged_update(err_staged, needs_uac=True)
                self.assertFalse(ok_err)
                self.assertIsNone(frame._latest_update_result)
                self.assertFalse(err_stage.exists())

                # Manual update check moves focus off btn_check_update before disabling and speaks notice.
                frame._update_check_in_flight = False
                frame.btn_check_update.Enable(True)
                with patch('elite_access.launcher_window.wx.Window.FindFocus', return_value=frame.btn_check_update), \
                     patch.object(frame.status_ctrl, 'SetFocus', side_effect=lambda: self.assertTrue(frame.btn_check_update.IsEnabled())) as status_focus, \
                     patch.object(self.controller, '_speak_notice') as speak_fn, \
                     patch('elite_access.launcher_window.threading.Thread') as thread_cls:
                    frame._start_update_check(manual=True)
                status_focus.assert_called_once()
                self.assertFalse(frame.btn_check_update.IsEnabled())
                speak_fn.assert_called_once()
                self.assertIn('Checking for updates', speak_fn.call_args.args[0])
                thread_cls.return_value.start.assert_called_once()
                frame._update_check_in_flight = False

                # Failed update result skips startup auto-check so rollback speech is not interrupted.
                self.controller.update_setting(auto_check_updates=True)
                fail_stage = Path(tempfile.mkdtemp(prefix='eda-update-fail-'))
                fail_done = fail_stage / 'update-done.json'
                fail_done.write_text(json.dumps({'ok': False, 'rolled_back': True, 'error': 'disk full', 'staging_root': str(fail_stage)}), encoding='utf-8')
                with patch.object(self.controller, 'start'), \
                     patch.object(self.controller, '_speak_notice') as fail_speak, \
                     patch.object(LauncherFrame, '_start_update_check') as start_chk:
                    fail_frame = LauncherFrame(self.controller, auto_start=True, update_result_file=fail_done)
                    try:
                        start_chk.assert_not_called()
                    finally:
                        fail_frame.Close()
                        self._app.ProcessPendingEvents()
                fail_speak.assert_called_once()
                self.assertFalse(fail_done.exists())
                self.assertFalse(fail_stage.exists())

                # Successful update result still allows startup auto-check when enabled.
                ok_stage = Path(tempfile.mkdtemp(prefix='eda-update-ok-'))
                ok_done = ok_stage / 'update-done.json'
                ok_done.write_text(json.dumps({'ok': True, 'version': '1.0.0-beta.3', 'staging_root': str(ok_stage)}), encoding='utf-8')
                with patch.object(self.controller, 'start'), \
                     patch.object(self.controller, '_speak_notice'), \
                     patch.object(LauncherFrame, '_start_update_check') as start_chk:
                    ok_frame = LauncherFrame(self.controller, auto_start=True, update_result_file=ok_done)
                    try:
                        start_chk.assert_called_once_with(manual=False)
                    finally:
                        ok_frame.Close()
                        self._app.ProcessPendingEvents()
                self.assertFalse(ok_stage.exists())
            finally:
                if not frame._closing:
                    frame.Close()
                self._app.ProcessPendingEvents()


if __name__ == '__main__':
    unittest.main()
