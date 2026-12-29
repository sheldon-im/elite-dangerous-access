"""Window-only wxPython NVDA-accessible launcher for Elite Dangerous Access.

Intentionally has NO system tray icon: closing the window cleanly stops the
accessibility worker while leaving Elite Dangerous running.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes as W
import os
from pathlib import Path
import shutil
import sys
import threading
import time
from typing import Any, Callable, Sequence

import wx

from . import i18n
from .launcher_controller import (
    LauncherController,
    LauncherSnapshot,
    audio_volume_label,
    language_label,
    verbosity_label,
)
from .launcher_settings import (
    DEFAULT_AUDIO_VOLUME_PERCENT,
    VALID_AUDIO_VOLUMES,
    VALID_LANGUAGES,
    VALID_VERBOSITIES,
)
from .launcher_safety_controls import LauncherSafetyControls
from .launcher_tabs import EliteLauncherTabs
from .launcher_uia_proxy import LauncherUiaProxy
from . import updater as _updater
from .updater_dialog import (
    UpdateDialog,
    consume_temp_update_result,
    prompt_uac_confirmation,
    update_button_label,
)


WINDOW_TITLE_KO = 'Elite Dangerous 접근성 실행기'
WINDOW_TITLE_EN = 'Elite Dangerous Accessibility Launcher'
WINDOW_TITLES: tuple[str, ...] = (WINDOW_TITLE_KO, WINDOW_TITLE_EN)
SINGLE_INSTANCE_MUTEX = 'Local\\EliteDangerousAccessLauncherMutex'
_ERROR_ALREADY_EXISTS = 183


def window_title(*, lang: str | None = None) -> str:
    return i18n.pick(WINDOW_TITLE_KO, WINDOW_TITLE_EN, lang=lang)


def __getattr__(name: str):
    if name == 'WINDOW_TITLE':
        return window_title()
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def wait_for_pid_exit(pid: int, *, timeout: float = 10.0) -> bool:
    """Wait up to ``timeout`` seconds for a previous launcher PID to exit (hot restart)."""
    if os.name != 'nt' or pid <= 0 or pid == os.getpid():
        return True
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
    kernel.OpenProcess.restype = W.HANDLE
    kernel.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
    kernel.WaitForSingleObject.restype = W.DWORD
    kernel.CloseHandle.argtypes = [W.HANDLE]
    kernel.CloseHandle.restype = W.BOOL
    handle = kernel.OpenProcess(0x00100000, False, int(pid))  # SYNCHRONIZE
    if not handle:
        return True
    try:
        ms = max(0, min(30_000, int(timeout * 1000)))
        return kernel.WaitForSingleObject(handle, ms) == 0
    finally:
        kernel.CloseHandle(handle)


def _activate_existing_window(titles: str | Sequence[str] | None = None) -> bool:
    if os.name != 'nt':
        return False
    if titles is None:
        search_titles: tuple[str, ...] = WINDOW_TITLES
    elif isinstance(titles, str):
        search_titles = (titles,)
    else:
        search_titles = tuple(titles)
    user = ctypes.WinDLL('user32', use_last_error=True)
    user.FindWindowW.argtypes = [W.LPCWSTR, W.LPCWSTR]
    user.FindWindowW.restype = W.HWND
    user.ShowWindow.argtypes = [W.HWND, ctypes.c_int]
    user.ShowWindow.restype = W.BOOL
    user.SetForegroundWindow.argtypes = [W.HWND]
    user.SetForegroundWindow.restype = W.BOOL
    for candidate in search_titles:
        hwnd = user.FindWindowW(None, candidate)
        if hwnd:
            user.ShowWindow(hwnd, 9)  # SW_RESTORE
            user.SetForegroundWindow(hwnd)
            return True
    return False


class _SingleInstanceMutex:
    """Process-scoped named Windows mutex preventing duplicate launcher windows."""

    def __init__(self, name: str = SINGLE_INSTANCE_MUTEX) -> None:
        self._name = name
        self._handle: int | None = None
        self.already_running = False

    def acquire(self) -> bool:
        if os.name != 'nt':
            return True
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateMutexW.argtypes = [W.LPVOID, W.BOOL, W.LPCWSTR]
        kernel.CreateMutexW.restype = W.HANDLE
        handle = kernel.CreateMutexW(None, False, self._name)
        err = ctypes.get_last_error()
        if not handle:
            return True
        self._handle = handle
        if err == _ERROR_ALREADY_EXISTS:
            self.already_running = True
            self.release()
            return False
        return True

    def release(self) -> None:
        if self._handle is not None and os.name == 'nt':
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.CloseHandle.argtypes = [W.HANDLE]
            kernel.CloseHandle.restype = W.BOOL
            kernel.CloseHandle(self._handle)
            self._handle = None


class ShortcutHelpDialog(wx.Dialog):
    """Accessible read-only dialog presenting all mod shortcuts."""

    def __init__(self, parent: wx.Window | None, help_text: str) -> None:
        super().__init__(
            parent,
            title=i18n.pick('단축키 도움말', 'Shortcut Help'),
            size=(620, 480),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        panel = wx.Panel(self)
        sizer = wx.BoxSizer(wx.VERTICAL)
        self.text_ctrl = wx.TextCtrl(
            panel,
            value=help_text,
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.VSCROLL,
        )
        self.text_ctrl.SetName(i18n.pick('단축키 도움말 내용', 'Shortcut help content'))
        sizer.Add(self.text_ctrl, 1, wx.EXPAND | wx.ALL, 10)
        self.close_btn = wx.Button(panel, id=wx.ID_CLOSE, label=i18n.pick('닫기(&C)', '&Close'))
        self.close_btn.SetDefault()
        self.close_btn.Bind(wx.EVT_BUTTON, lambda _evt: self.EndModal(wx.ID_CLOSE))
        sizer.Add(self.close_btn, 0, wx.ALIGN_RIGHT | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        panel.SetSizer(sizer)
        self.SetEscapeId(wx.ID_CLOSE)
        self.text_ctrl.SetFocus()


class LauncherFrame(wx.Frame):
    """Single top-level NVDA-accessible window for Elite Dangerous Access (window-only)."""

    def __init__(
        self,
        controller: LauncherController,
        *,
        auto_start: bool = True,
        launcher_proxy: LauncherUiaProxy | None = None,
        update_result_file: Path | None = None,
        check_update_fn: Callable[..., _updater.UpdateCheckResult] | None = None,
        download_update_fn: Callable[..., _updater.StagedUpdate] | None = None,
        launch_applier_fn: Callable[..., _updater.UpdateApplyLaunchResult] | None = None,
        writable_fn: Callable[[Path], bool] | None = None,
    ) -> None:
        super().__init__(
            None,
            title=window_title(),
            size=(740, 770),
            style=wx.DEFAULT_FRAME_STYLE,
        )
        self.SetMinSize((620, 635))
        self.controller = controller
        self._closing = False
        self._restart_on_close = False
        self._updating_on_close = False
        self._last_status_text = ''
        self._last_raw_status_text = ''
        self._update_banner_text = ''
        self._update_check_in_flight = False
        self._latest_update_result: _updater.UpdateCheckResult | None = None
        self._update_cancel_event = threading.Event()
        self._check_update_fn = check_update_fn or _updater.check_for_update
        self._download_update_fn = download_update_fn or _updater.download_and_stage_update
        self._launch_applier_fn = launch_applier_fn or _updater.launch_update_applier
        self._writable_fn = writable_fn or _updater.is_install_dir_writable
        self._last_log_text = ''
        self._last_phase = ''
        self._rendered_lang: str | None = None

        outer = wx.Panel(self)
        self._outer = outer
        outer_sizer = wx.BoxSizer(wx.VERTICAL)
        self.notebook = wx.Notebook(outer)

        # Tab 0: Accessibility Mod Controls
        panel = wx.Panel(self.notebook)
        self._panel = panel
        self.tab_mod = panel
        root = wx.BoxSizer(wx.VERTICAL)

        # 1. Status overview group
        self.status_box = wx.StaticBox(panel, label='')
        status_sizer = wx.StaticBoxSizer(self.status_box, wx.VERTICAL)
        self.status_ctrl = wx.TextCtrl(
            self.status_box,
            value='',
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.VSCROLL,
            size=(-1, 132),
        )
        status_sizer.Add(self.status_ctrl, 1, wx.EXPAND | wx.ALL, 6)
        root.Add(status_sizer, 0, wx.EXPAND | wx.ALL, 8)

        # 2. Primary mode control buttons (mod lifecycle only; launcher/game launch lives in unified Elite Launcher gate)
        self.ctrl_box = wx.StaticBox(panel, label='')
        ctrl_sizer = wx.StaticBoxSizer(self.ctrl_box, wx.VERTICAL)
        row1 = wx.BoxSizer(wx.HORIZONTAL)
        self.btn_toggle = wx.Button(self.ctrl_box, label='')
        self.btn_reconnect = wx.Button(self.ctrl_box, label='')
        row1.Add(self.btn_toggle, 1, wx.EXPAND | wx.RIGHT, 6)
        row1.Add(self.btn_reconnect, 1, wx.EXPAND)
        ctrl_sizer.Add(row1, 0, wx.EXPAND | wx.ALL, 6)

        row2 = wx.BoxSizer(wx.HORIZONTAL)
        self.btn_restart = wx.Button(self.ctrl_box, label='')
        self.btn_exit = wx.Button(self.ctrl_box, label='')
        row2.Add(self.btn_restart, 1, wx.EXPAND | wx.RIGHT, 6)
        row2.Add(self.btn_exit, 1, wx.EXPAND)
        ctrl_sizer.Add(row2, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        root.Add(ctrl_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)

        # 3. Persisted accessibility settings
        self.settings_box = wx.StaticBox(panel, label='')
        set_sizer = wx.StaticBoxSizer(self.settings_box, wx.VERTICAL)
        verb_row = wx.BoxSizer(wx.HORIZONTAL)
        self.lbl_verbosity = wx.StaticText(self.settings_box, label='')
        self._verbosity_choices = [verbosity_label(v) for v in VALID_VERBOSITIES]
        self.choice_verbosity = wx.Choice(self.settings_box, choices=self._verbosity_choices)
        verb_row.Add(self.lbl_verbosity, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        verb_row.Add(self.choice_verbosity, 1, wx.EXPAND)
        set_sizer.Add(verb_row, 0, wx.EXPAND | wx.ALL, 6)

        lang_row = wx.BoxSizer(wx.HORIZONTAL)
        self.lbl_language = wx.StaticText(self.settings_box, label='')
        self._language_choices = [language_label(code) for code in VALID_LANGUAGES]
        self.choice_language = wx.Choice(self.settings_box, choices=self._language_choices)
        lang_row.Add(self.lbl_language, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        lang_row.Add(self.choice_language, 1, wx.EXPAND)
        set_sizer.Add(lang_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)

        vol_row = wx.BoxSizer(wx.HORIZONTAL)
        self.lbl_audio_volume = wx.StaticText(self.settings_box, label='')
        self._audio_volume_choices = [audio_volume_label(v) for v in VALID_AUDIO_VOLUMES]
        self.choice_audio_volume = wx.Choice(self.settings_box, choices=self._audio_volume_choices)
        vol_row.Add(self.lbl_audio_volume, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        vol_row.Add(self.choice_audio_volume, 1, wx.EXPAND)
        set_sizer.Add(vol_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)

        self.chk_horizon = wx.CheckBox(self.settings_box, label='')
        self.chk_proximity = wx.CheckBox(self.settings_box, label='')
        self.chk_post_jump = wx.CheckBox(self.settings_box, label='')
        self.chk_mining_sonar = wx.CheckBox(self.settings_box, label='')
        self.chk_auto_attach = wx.CheckBox(self.settings_box, label='')
        self.chk_eddn = wx.CheckBox(self.settings_box, label='')
        self.chk_auto_check_updates = wx.CheckBox(self.settings_box, label='')
        self._setting_checkboxes = (
            self.chk_horizon, self.chk_proximity, self.chk_post_jump, self.chk_mining_sonar,
            self.chk_auto_attach, self.chk_eddn, self.chk_auto_check_updates,
        )
        for chk in self._setting_checkboxes:
            set_sizer.Add(chk, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        self.safety_controls = LauncherSafetyControls(
            self.settings_box, set_sizer, on_change=self._on_safety_control_changed, wx_mod=wx,
        )
        root.Add(set_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)

        # 4. Tools & keyboard preset
        self.tools_box = wx.StaticBox(panel, label='')
        tools_outer = wx.StaticBoxSizer(self.tools_box, wx.VERTICAL)
        tools_sizer = wx.BoxSizer(wx.HORIZONTAL)
        self.btn_preset_apply = wx.Button(self.tools_box, label='')
        self.btn_preset_restore = wx.Button(self.tools_box, label='')
        self.btn_speech_test = wx.Button(self.tools_box, label='')
        self.btn_help = wx.Button(self.tools_box, label='')
        tools_sizer.Add(self.btn_preset_apply, 1, wx.EXPAND | wx.ALL, 4)
        tools_sizer.Add(self.btn_preset_restore, 1, wx.EXPAND | wx.ALL, 4)
        tools_sizer.Add(self.btn_speech_test, 1, wx.EXPAND | wx.ALL, 4)
        tools_sizer.Add(self.btn_help, 1, wx.EXPAND | wx.ALL, 4)
        tools_outer.Add(tools_sizer, 0, wx.EXPAND)
        self.btn_check_update = wx.Button(self.tools_box, label='')
        tools_outer.Add(self.btn_check_update, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 4)
        root.Add(tools_outer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)

        # 5. Activity log
        self.log_box = wx.StaticBox(panel, label='')
        log_sizer = wx.StaticBoxSizer(self.log_box, wx.VERTICAL)
        self.log_ctrl = wx.TextCtrl(
            self.log_box,
            value='',
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.VSCROLL,
        )
        log_sizer.Add(self.log_ctrl, 1, wx.EXPAND | wx.ALL, 6)
        root.Add(log_sizer, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)

        panel.SetSizer(root)
        self.notebook.AddPage(panel, '')

        # Tabs 1..3: Integrated Elite Dangerous Launcher controls, settings, and GalNet news
        self.launcher_tabs = EliteLauncherTabs(
            self.notebook,
            self.controller.project,
            proxy=launcher_proxy,
            on_open_via_steam=self.controller.open_launcher_via_steam,
            auto_sync=auto_start,
        )

        outer_sizer.Add(self.notebook, 1, wx.EXPAND | wx.ALL, 6)
        outer.SetSizer(outer_sizer)

        # Wire events
        self.notebook.Bind(wx.EVT_NOTEBOOK_PAGE_CHANGED, self._on_notebook_page_changed)
        self.btn_toggle.Bind(wx.EVT_BUTTON, self._on_toggle)
        self.btn_reconnect.Bind(wx.EVT_BUTTON, self._on_reconnect)
        self.btn_restart.Bind(wx.EVT_BUTTON, self._on_restart_launcher)
        self.btn_exit.Bind(wx.EVT_BUTTON, self._on_exit_button)
        self.choice_verbosity.Bind(wx.EVT_CHOICE, self._on_verbosity_changed)
        self.choice_language.Bind(wx.EVT_CHOICE, self._on_language_changed)
        self.choice_audio_volume.Bind(wx.EVT_CHOICE, self._on_audio_volume_changed)
        for chk in self._setting_checkboxes:
            chk.Bind(wx.EVT_CHECKBOX, self._on_checkbox_changed)
        self.btn_preset_apply.Bind(wx.EVT_BUTTON, self._on_preset_apply)
        self.btn_preset_restore.Bind(wx.EVT_BUTTON, self._on_preset_restore)
        self.btn_speech_test.Bind(wx.EVT_BUTTON, self._on_speech_test)
        self.btn_help.Bind(wx.EVT_BUTTON, self._on_help)
        self.btn_check_update.Bind(wx.EVT_BUTTON, self._on_check_update)
        self.Bind(wx.EVT_CLOSE, self._on_close)

        self.controller.set_on_update(self._schedule_refresh)
        initial_snap = self.controller.snapshot()
        self.refresh_language(active_or_waiting=initial_snap.active_or_waiting)
        self.apply_snapshot(initial_snap)
        update_failed = bool(update_result_file is not None and self._report_update_result_file(update_result_file, speak=auto_start))
        if auto_start:
            self.controller.start()
            if initial_snap.settings.auto_check_updates and not update_failed:
                self._start_update_check(manual=False)
        if not initial_snap.game_detected:
            self.notebook.SetSelection(self.launcher_tabs.controls_page_index)
            self.launcher_tabs.expect_launcher_ready_focus()
            self.launcher_tabs.btn_primary.SetFocus()
        else:
            self.btn_toggle.SetFocus()

    @property
    def btn_launch_game(self) -> wx.Button:
        """Unified launch/play gate button shared with the Elite Launcher tab."""
        return self.launcher_tabs.btn_primary

    @staticmethod
    def _toggle_label(active_or_waiting: bool) -> str:
        if active_or_waiting:
            return i18n.pick('안내 일시정지(&P)', '&Pause Guidance')
        return i18n.pick('안내 시작(&S)', '&Start Guidance')

    def refresh_language(self, *, active_or_waiting: bool | None = None) -> None:
        """Re-apply all localized window titles, group labels, mnemonics, choices, and accessible names."""
        if active_or_waiting is None:
            active_or_waiting = self.controller.snapshot().active_or_waiting
        self._rendered_lang = i18n.current_language()

        self.SetTitle(window_title())
        self.notebook.SetName(i18n.pick('기능 탭', 'Feature Tabs'))
        self.notebook.SetPageText(0, i18n.pick('모드', 'Mod'))

        self.status_box.SetLabel(i18n.pick('현재 상태', 'Current Status'))
        self.status_ctrl.SetName(i18n.pick('현재 상태', 'Current Status'))

        self.ctrl_box.SetLabel(i18n.pick('모드 제어', 'Mod Controls'))
        self.btn_toggle.SetLabel(self._toggle_label(active_or_waiting))
        self.btn_reconnect.SetLabel(i18n.pick('모드 재연결(&R)', '&Reconnect Mod'))
        self.btn_restart.SetLabel(i18n.pick('실행기 재시작(&L)', 'Restart &Launcher'))
        self.btn_exit.SetLabel(i18n.pick('종료 - 게임 유지(&X)', 'E&xit (Keep Game)'))

        self.settings_box.SetLabel(i18n.pick('접근성 설정', 'Accessibility Settings'))
        self.lbl_verbosity.SetLabel(i18n.pick('안내량(&V):', '&Verbosity:'))
        prev_verb = self.choice_verbosity.GetSelection()
        self._verbosity_choices = [verbosity_label(v) for v in VALID_VERBOSITIES]
        self.choice_verbosity.Set(self._verbosity_choices)
        if prev_verb != wx.NOT_FOUND:
            self.choice_verbosity.SetSelection(prev_verb)
        self.choice_verbosity.SetName(i18n.pick('안내량', 'Verbosity'))

        self.lbl_language.SetLabel(i18n.pick('언어(&I):', 'Mod Language (&I):'))
        prev_lang = self.choice_language.GetSelection()
        self._language_choices = [language_label(code) for code in VALID_LANGUAGES]
        self.choice_language.Set(self._language_choices)
        if prev_lang != wx.NOT_FOUND:
            self.choice_language.SetSelection(prev_lang)
        self.choice_language.SetName(i18n.pick('언어', 'Mod Language'))

        self.lbl_audio_volume.SetLabel(i18n.pick('오디오 비콘 음량(&B):', 'Audio &Beacon Volume:'))
        prev_vol = self.choice_audio_volume.GetSelection()
        self._audio_volume_choices = [audio_volume_label(v) for v in VALID_AUDIO_VOLUMES]
        self.choice_audio_volume.Set(self._audio_volume_choices)
        if prev_vol != wx.NOT_FOUND:
            self.choice_audio_volume.SetSelection(prev_vol)
        self.choice_audio_volume.SetName(i18n.pick('오디오 비콘 음량', 'Audio Beacon Volume'))

        self.chk_horizon.SetLabel(i18n.pick('수평 유도음 자동 사용(&H)', 'Auto-enable &Horizon Audio Beacon'))
        self.chk_proximity.SetLabel(i18n.pick('근접 오디오 알림 사용(&O)', 'Enable Pr&oximity Audio Alerts'))
        self.chk_post_jump.SetLabel(i18n.pick('도약 후 항성 자동 회피(&A)', 'Post-Jump Star &Avoidance'))
        self.chk_mining_sonar.SetLabel(i18n.pick('채굴 소행성 소나 사용(&N)', 'Enable Mining Asteroid Sonar (&N)'))
        self.chk_auto_attach.SetLabel(
            i18n.pick('실행 시 실행 중인 게임에 자동 연결(&C)', 'Auto-&Connect to Running Game on Startup'),
        )
        self.chk_eddn.SetLabel(
            i18n.pick(
                '익명 시장·성계 데이터를 EDDN에 기여(&E)',
                'Share anonymized market and system data with &EDDN',
            ),
        )

        self.chk_auto_check_updates.SetLabel(
            i18n.pick('시작 시 업데이트 자동 확인(&W)', 'Auto-check for updates on startup (&W)'),
        )

        self.tools_box.SetLabel(i18n.pick('도구 및 키보드 프리셋', 'Tools & Keyboard Preset'))
        self.btn_preset_apply.SetLabel(i18n.pick('키보드 프리셋 적용(&K)', 'Apply &Keyboard Preset'))
        self.btn_preset_restore.SetLabel(i18n.pick('키보드 프리셋 복원(&U)', 'Restore Keyboard Preset (&U)'))
        self.btn_speech_test.SetLabel(i18n.pick('NVDA 음성 테스트(&T)', '&Test NVDA Speech'))
        self.btn_help.SetLabel(i18n.pick('단축키 도움말(&D)', 'Shortcut Help (&D)'))
        self.btn_check_update.SetLabel(
            update_button_label(self._latest_update_result, checking=self._update_check_in_flight),
        )
        if self._latest_update_result is not None and self._update_banner_text:
            summary = _updater.format_update_check_summary(self._latest_update_result)
            self._update_banner_text = i18n.t('업데이트: {summary}', 'Update: {summary}', summary=summary)
            self._refresh_status_banner()

        self.log_box.SetLabel(i18n.pick('최근 활동 로그', 'Recent Activity Log'))
        self.log_ctrl.SetName(i18n.pick('최근 활동 로그', 'Recent Activity Log'))

        self.safety_controls.refresh_language()
        self.launcher_tabs.refresh_language()
        self._panel.Layout()
        self._outer.Layout()

    def _schedule_refresh(self, snap: LauncherSnapshot) -> None:
        if self._closing:
            return
        try:
            wx.CallAfter(self.apply_snapshot, snap)
        except RuntimeError:
            pass

    def apply_snapshot(self, snap: LauncherSnapshot) -> None:
        if self._closing:
            return
        try:
            if not self:
                return
        except RuntimeError:
            return
        if i18n.current_language() != self._rendered_lang:
            self.refresh_language(active_or_waiting=snap.active_or_waiting)
        self._last_raw_status_text = snap.status_text
        combined_status = (
            f'{snap.status_text}\r\n{self._update_banner_text}'
            if self._update_banner_text
            else snap.status_text
        )
        if combined_status != self._last_status_text:
            self._last_status_text = combined_status
            self.status_ctrl.ChangeValue(combined_status)
        log_text = '\r\n'.join(snap.log_lines)
        if log_text != self._last_log_text:
            self._last_log_text = log_text
            self.log_ctrl.ChangeValue(log_text)
            self.log_ctrl.SetInsertionPointEnd()
        desired_toggle = self._toggle_label(snap.active_or_waiting)
        if self.btn_toggle.GetLabel() != desired_toggle:
            self.btn_toggle.SetLabel(desired_toggle)
        self.launcher_tabs.sync_controller_snapshot(
            phase=snap.phase,
            game_detected=snap.game_detected,
        )
        prev_phase = self._last_phase
        self._last_phase = snap.phase
        if prev_phase == 'launching_game' and snap.phase == 'waiting_for_game':
            self.notebook.SetSelection(self.launcher_tabs.controls_page_index)
            self.launcher_tabs.arm_focus_guard(
                self.launcher_tabs.ACTION_GUARD_S,
                target=self.launcher_tabs.btn_primary,
            )
            self.launcher_tabs.wake_monitor()

        verb_idx = VALID_VERBOSITIES.index(snap.settings.verbosity) if snap.settings.verbosity in VALID_VERBOSITIES else 1
        if self.choice_verbosity.GetSelection() != verb_idx:
            self.choice_verbosity.SetSelection(verb_idx)
        lang_idx = VALID_LANGUAGES.index(snap.settings.language) if snap.settings.language in VALID_LANGUAGES else 0
        if self.choice_language.GetSelection() != lang_idx:
            self.choice_language.SetSelection(lang_idx)
        vol_idx = (
            VALID_AUDIO_VOLUMES.index(snap.settings.audio_volume_percent)
            if snap.settings.audio_volume_percent in VALID_AUDIO_VOLUMES
            else VALID_AUDIO_VOLUMES.index(DEFAULT_AUDIO_VOLUME_PERCENT)
        )
        if self.choice_audio_volume.GetSelection() != vol_idx:
            self.choice_audio_volume.SetSelection(vol_idx)
        for chk, val in (
            (self.chk_horizon, snap.settings.horizon_beacon_enabled),
            (self.chk_proximity, snap.settings.proximity_audio_enabled),
            (self.chk_post_jump, snap.settings.post_jump_avoidance_enabled),
            (self.chk_mining_sonar, snap.settings.mining_sonar_enabled),
            (self.chk_auto_attach, snap.settings.auto_attach),
            (self.chk_eddn, snap.settings.eddn_enabled),
            (self.chk_auto_check_updates, snap.settings.auto_check_updates),
        ):
            if chk.GetValue() != val:
                chk.SetValue(val)
        self.safety_controls.apply_settings(snap.settings)

    def _on_toggle(self, _evt: wx.CommandEvent) -> None:
        snap = self.controller.snapshot()
        if snap.active_or_waiting:
            self.controller.pause_mod()
        else:
            self.controller.start_or_resume()

    def _on_reconnect(self, _evt: wx.CommandEvent) -> None:
        self.controller.reconnect_mod()

    def _on_notebook_page_changed(self, evt: wx.BookCtrlEvent) -> None:
        self.launcher_tabs.on_tab_selected(evt.GetSelection())
        evt.Skip()

    def _on_restart_launcher(self, _evt: wx.CommandEvent) -> None:
        self._restart_on_close = True
        self.Close()

    def _on_exit_button(self, _evt: wx.CommandEvent) -> None:
        self.Close()

    def _on_verbosity_changed(self, _evt: wx.CommandEvent) -> None:
        sel = self.choice_verbosity.GetSelection()
        if 0 <= sel < len(VALID_VERBOSITIES):
            self.controller.update_setting(verbosity=VALID_VERBOSITIES[sel])

    def _on_language_changed(self, _evt: wx.CommandEvent) -> None:
        sel = self.choice_language.GetSelection()
        if 0 <= sel < len(VALID_LANGUAGES):
            self.controller.update_setting(language=VALID_LANGUAGES[sel])
            snap = self.controller.snapshot()
            self.refresh_language(active_or_waiting=snap.active_or_waiting)
            self.apply_snapshot(snap)

    def _on_audio_volume_changed(self, _evt: wx.CommandEvent) -> None:
        sel = self.choice_audio_volume.GetSelection()
        if 0 <= sel < len(VALID_AUDIO_VOLUMES):
            self.controller.update_setting(audio_volume_percent=VALID_AUDIO_VOLUMES[sel])

    def _on_checkbox_changed(self, _evt: wx.CommandEvent) -> None:
        updated = self.controller.update_setting(
            horizon_beacon_enabled=bool(self.chk_horizon.GetValue()),
            proximity_audio_enabled=bool(self.chk_proximity.GetValue()),
            post_jump_avoidance_enabled=bool(self.chk_post_jump.GetValue()),
            mining_sonar_enabled=bool(self.chk_mining_sonar.GetValue()),
            auto_attach=bool(self.chk_auto_attach.GetValue()),
            eddn_enabled=bool(self.chk_eddn.GetValue()),
            auto_check_updates=bool(self.chk_auto_check_updates.GetValue()),
        )
        self.safety_controls.apply_settings(updated)

    def _on_safety_control_changed(self, updates: dict[str, Any]) -> None:
        updated = self.controller.update_setting(**updates)
        self.chk_proximity.SetValue(updated.proximity_audio_enabled)
        self.chk_post_jump.SetValue(updated.post_jump_avoidance_enabled)
        self.safety_controls.apply_settings(updated)

    def _on_preset_apply(self, _evt: wx.CommandEvent) -> None:
        try:
            self.controller.apply_preset()
        except Exception as error:
            wx.MessageBox(
                i18n.t(
                    '키보드 프리셋 적용 실패:\n{error}',
                    'Failed to apply keyboard preset:\n{error}',
                    error=error,
                ),
                window_title(),
                wx.OK | wx.ICON_ERROR,
                self,
            )

    def _on_preset_restore(self, _evt: wx.CommandEvent) -> None:
        try:
            self.controller.restore_preset()
        except Exception as error:
            wx.MessageBox(
                i18n.t(
                    '키보드 프리셋 복원 실패:\n{error}',
                    'Failed to restore keyboard preset:\n{error}',
                    error=error,
                ),
                window_title(),
                wx.OK | wx.ICON_ERROR,
                self,
            )

    def _on_speech_test(self, _evt: wx.CommandEvent) -> None:
        self.controller.test_speech()

    def _on_help(self, _evt: wx.CommandEvent) -> None:
        dlg = ShortcutHelpDialog(self, self.controller.shortcut_help_text())
        try:
            dlg.ShowModal()
        finally:
            dlg.Destroy()

    def _refresh_status_banner(self) -> None:
        base = self._last_raw_status_text
        combined = f'{base}\r\n{self._update_banner_text}' if self._update_banner_text and base else (base or self._update_banner_text)
        if combined != self._last_status_text:
            self._last_status_text = combined
            self.status_ctrl.ChangeValue(combined)

    def _report_update_result_file(self, result_file: Path, *, speak: bool) -> bool:
        payload = consume_temp_update_result(result_file)
        if not payload:
            return False
        msg = _updater.format_update_result_message(payload)
        self.controller._append_log(msg)
        if speak:
            try:
                wx.CallAfter(self.controller._speak_notice, msg)
            except RuntimeError:
                pass
        return not bool(payload.get('ok'))

    def _is_foreground_for_update_prompt(self) -> bool:
        try:
            return bool(self.IsShown() and self.IsActive())
        except RuntimeError:
            return False

    def _on_check_update(self, _evt: wx.CommandEvent | None = None) -> None:
        cached = self._latest_update_result
        if cached is not None and cached.status in ('update_available', 'hotfix_available') and not self._update_check_in_flight:
            self._open_update_dialog(cached)
            return
        self._start_update_check(manual=True)

    def _start_update_check(self, *, manual: bool) -> None:
        if self._closing or self._update_check_in_flight:
            return
        self._update_check_in_flight = True
        if wx.Window.FindFocus() is self.btn_check_update:
            self.status_ctrl.SetFocus()
        self.btn_check_update.Enable(False)
        self.btn_check_update.SetLabel(update_button_label(self._latest_update_result, checking=True))
        if manual:
            msg = i18n.pick('최신 업데이트를 확인하는 중입니다...', 'Checking for updates...')
            self.controller._append_log(msg)
            self.controller._speak_notice(msg)

        def _worker() -> None:
            if not manual:
                _updater.cleanup_stale_staging_dirs()
            try:
                res = self._check_update_fn(self.controller.project, cancel_event=self._update_cancel_event)
            except Exception as err:
                res = _updater.UpdateCheckResult(
                    'error', _updater.read_installed_build(self.controller.project), None, '', str(err), False, False,
                )
            if not self._closing:
                try:
                    wx.CallAfter(self._on_update_check_done, res, manual)
                except RuntimeError:
                    pass

        threading.Thread(target=_worker, name='launcher-update-check', daemon=True).start()

    def _on_update_check_done(self, result: _updater.UpdateCheckResult, manual: bool) -> None:
        self._update_check_in_flight = False
        if self._closing:
            return
        self._latest_update_result = result if result.status in ('update_available', 'hotfix_available') else None
        self.btn_check_update.Enable(True)
        self.btn_check_update.SetLabel(update_button_label(self._latest_update_result, checking=False))
        summary = _updater.format_update_check_summary(result)
        if result.status in ('update_available', 'hotfix_available'):
            self._update_banner_text = i18n.t('업데이트: {summary}', 'Update: {summary}', summary=summary)
            self._refresh_status_banner()
            self.controller._append_log(summary)
            snap = self.controller.snapshot()
            if manual or (self._is_foreground_for_update_prompt() and not snap.game_detected and snap.phase != 'launching_game'):
                self._open_update_dialog(result)
            return
        self._update_banner_text = ''
        self._refresh_status_banner()
        if manual or result.revocation_soft_failed or result.status == 'error':
            self.controller._append_log(summary)
        if manual:
            icon = wx.ICON_ERROR if result.status == 'error' else wx.ICON_INFORMATION
            wx.MessageBox(summary, window_title(), wx.OK | icon, self)

    def _clear_cached_update(self) -> None:
        self._latest_update_result, self._update_banner_text = None, ''
        self.btn_check_update.SetLabel(update_button_label(None, checking=False))
        self._refresh_status_banner()

    def _open_update_dialog(self, result: _updater.UpdateCheckResult) -> None:
        if self._closing:
            return
        game_running = bool(self.controller.snapshot().game_detected)
        needs_uac = bool(result.can_apply and not self._writable_fn(self.controller.project))
        dlg = UpdateDialog(
            self, result, game_running=game_running, needs_uac=needs_uac,
            download_fn=self._download_update_fn, on_log=self.controller._append_log,
            on_notice=self.controller._speak_notice,
        )
        try:
            choice, staged, failed = dlg.ShowModal(), dlg.staged_update, getattr(dlg, 'download_failed', False) is True
        finally:
            dlg.Destroy()
        if choice != wx.ID_OK or staged is None or self._closing:
            if staged is not None:
                shutil.rmtree(staged.staging_root, ignore_errors=True)
            if failed and not self._closing:
                self._clear_cached_update()
            return
        self._apply_staged_update(staged, needs_uac=needs_uac)

    def _apply_staged_update(self, staged: _updater.StagedUpdate, *, needs_uac: bool) -> bool:
        if needs_uac and not prompt_uac_confirmation(self, window_title()):
            shutil.rmtree(staged.staging_root, ignore_errors=True)
            self.controller._append_log(i18n.pick('업데이트가 취소되었습니다.', 'Update was cancelled.'))
            return False
        launch_res = self._launch_applier_fn(
            self.controller.project,
            staged,
            current_pid=os.getpid(),
            install_root=self.controller.snapshot().settings.install_root,
            force_uac=needs_uac,
        )
        if not launch_res.launched or launch_res.cancelled:
            shutil.rmtree(staged.staging_root, ignore_errors=True)
            if not launch_res.cancelled:
                self._clear_cached_update()
            detail = launch_res.error or i18n.pick('업데이트가 취소되었습니다.', 'Update was cancelled.')
            self.controller._append_log(detail)
            icon = wx.ICON_INFORMATION if launch_res.cancelled else wx.ICON_ERROR
            wx.MessageBox(detail, window_title(), wx.OK | icon, self)
            return False
        if launch_res.error:
            self.controller._append_log(launch_res.error)
        notice = i18n.pick(
            '업데이트를 적용하고 실행기를 다시 시작합니다. 게임은 계속 실행됩니다.',
            'Applying update and restarting launcher. The game will stay running.',
        )
        self.controller._append_log(notice)
        self.controller._speak_notice(notice)
        self._restart_on_close = False
        self._updating_on_close = True
        self.Close()
        return True

    def _on_close(self, _evt: wx.CloseEvent) -> None:
        if self._closing:
            return
        self._closing = True
        self._update_cancel_event.set()
        self.launcher_tabs.mark_closing()
        self.controller.set_on_update(None)
        if self._restart_on_close and not self._updating_on_close:
            try:
                self.controller.spawn_replacement_launcher()
            except Exception:
                pass
        self.controller.shutdown(timeout=5.0)
        self.Destroy()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='access-gui',
        description=i18n.pick(
            'Elite Dangerous 접근성 실행기 (창 전용)',
            'Elite Dangerous Accessibility Launcher (window-only)',
        ),
    )
    parser.add_argument('--project', type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument('--install-root')
    parser.add_argument('--wait-pid', type=int, default=0)
    parser.add_argument('--update-result-file', type=Path, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)
    project_root = str(args.project.resolve())
    if project_root not in sys.path:
        sys.path.insert(0, project_root)

    if args.wait_pid > 0:
        wait_for_pid_exit(args.wait_pid, timeout=10.0)
        time.sleep(0.1)

    mutex = _SingleInstanceMutex()
    if not mutex.acquire():
        _activate_existing_window(WINDOW_TITLES)
        return 0

    try:
        app = wx.App(False)
        controller = LauncherController(args.project.resolve(), install_root=args.install_root)
        frame = LauncherFrame(controller, auto_start=True, update_result_file=args.update_result_file)
        frame.Show()
        app.MainLoop()
        return 0
    finally:
        mutex.release()


if __name__ == '__main__':
    raise SystemExit(main())
