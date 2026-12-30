"""Small native Windows primitives for the explicitly requested test runner."""
from __future__ import annotations
import ctypes
from ctypes import wintypes as W
import os
from pathlib import Path
import threading
import time

from .i18n import t

if os.name == 'nt':
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    user = ctypes.WinDLL('user32', use_last_error=True)
    kernel.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
    kernel.OpenProcess.restype = W.HANDLE
    kernel.CloseHandle.argtypes = [W.HANDLE]
    kernel.QueryFullProcessImageNameW.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR, ctypes.POINTER(W.DWORD)]
    kernel.GetProcessTimes.argtypes = [W.HANDLE, ctypes.POINTER(W.FILETIME), ctypes.POINTER(W.FILETIME), ctypes.POINTER(W.FILETIME), ctypes.POINTER(W.FILETIME)]
    kernel.GetExitCodeProcess.argtypes = [W.HANDLE, ctypes.POINTER(W.DWORD)]
    kernel.CreateToolhelp32Snapshot.argtypes = [W.DWORD, W.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = W.HANDLE
    user.GetForegroundWindow.restype = W.HWND
    user.GetWindowThreadProcessId.argtypes = [W.HWND, ctypes.POINTER(W.DWORD)]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [('dwSize', W.DWORD), ('cntUsage', W.DWORD), ('th32ProcessID', W.DWORD),
                ('th32DefaultHeapID', ctypes.c_size_t), ('th32ModuleID', W.DWORD), ('cntThreads', W.DWORD),
                ('th32ParentProcessID', W.DWORD), ('pcPriClassBase', W.LONG), ('dwFlags', W.DWORD), ('szExeFile', W.WCHAR * 260)]


def process_identity(pid: int) -> dict | None:
    if os.name != 'nt':
        return {'pid': pid, 'creation': 0, 'path': ''} if pid == os.getpid() else None
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        exit_code = W.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)) or exit_code.value != 259:
            return None
        buffer = ctypes.create_unicode_buffer(32768)
        size = W.DWORD(len(buffer))
        creation, exit_time, kern, usr = W.FILETIME(), W.FILETIME(), W.FILETIME(), W.FILETIME()
        if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return None
        if not kernel.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_time), ctypes.byref(kern), ctypes.byref(usr)):
            return None
        return {'pid': pid, 'path': buffer.value, 'creation': (creation.dwHighDateTime << 32) | creation.dwLowDateTime}
    finally:
        kernel.CloseHandle(handle)


def processes(name: str) -> list[dict]:
    if os.name != 'nt':
        return []
    kernel.Process32FirstW.argtypes = [W.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel.Process32NextW.argtypes = [W.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    found = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        success = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while success:
            if entry.szExeFile.casefold() == name.casefold():
                identity = process_identity(entry.th32ProcessID)
                if identity:
                    found.append(identity)
            success = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return found


def same_process(expected: dict) -> bool:
    actual = process_identity(expected['pid'])
    return actual is not None and actual['creation'] == expected['creation'] and actual['path'].casefold() == expected['path'].casefold()


def foreground_pid() -> int:
    pid = W.DWORD()
    user.GetWindowThreadProcessId(user.GetForegroundWindow(), ctypes.byref(pid))
    return pid.value


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [('wVk', W.WORD), ('wScan', W.WORD), ('dwFlags', W.DWORD), ('time', W.DWORD), ('dwExtraInfo', ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [('dx', W.LONG), ('dy', W.LONG), ('mouseData', W.DWORD), ('dwFlags', W.DWORD), ('time', W.DWORD), ('dwExtraInfo', ctypes.c_size_t)]


class INPUTUNION(ctypes.Union):
    _fields_ = [('ki', KEYBDINPUT), ('mi', MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ('u',)
    _fields_ = [('type', W.DWORD), ('u', INPUTUNION)]


ED_SYNTHETIC_EXTRA_INFO = 0x45444143

KEYS = {'Key_Up': (0x48, True), 'Key_Down': (0x50, True), 'Key_Left': (0x4B, True), 'Key_Right': (0x4D, True),
        'Key_Enter': (0x1C, False), 'Key_Escape': (0x01, False), 'Key_Space': (0x39, False), 'Key_Tab': (0x0F, False),
        'Key_LeftControl': (0x1D, False), 'Key_RightControl': (0x1D, True), 'Key_LeftShift': (0x2A, False),
        'Key_RightShift': (0x36, False), 'Key_LeftAlt': (0x38, False), 'Key_RightAlt': (0x38, True),
        'Key_Backspace': (0x0E, False), 'Key_Insert': (0x52, True), 'Key_Delete': (0x53, True),
        'Key_Home': (0x47, True), 'Key_End': (0x4F, True), 'Key_PageUp': (0x49, True), 'Key_PageDown': (0x51, True),
        'Key_Slash': (0x35, False), 'Key_Minus': (0x0C, False), 'Key_Equals': (0x0D, False),
        'Key_SemiColon': (0x27, False), 'Key_Apostrophe': (0x28, False), 'Key_Grave': (0x29, False),
        'Key_LeftBracket': (0x1A, False), 'Key_RightBracket': (0x1B, False), 'Key_BackSlash': (0x2B, False),
        'Key_Comma': (0x33, False), 'Key_Period': (0x34, False),
        'Key_F2': (0x3C, False), 'Key_F3': (0x3D, False), 'Key_F4': (0x3E, False), 'Key_F5': (0x3F, False)}
for alias, original in [('Key_UpArrow','Key_Up'),('Key_DownArrow','Key_Down'),('Key_LeftArrow','Key_Left'),('Key_RightArrow','Key_Right')]:
    KEYS[alias] = KEYS[original]
for letters, scans in [('QWERTYUIOP', range(0x10, 0x1A)), ('ASDFGHJKL', range(0x1E, 0x27)), ('ZXCVBNM', range(0x2C, 0x33)), ('1234567890', range(0x02, 0x0C))]:
    KEYS.update({'Key_' + letter: (scan, False) for letter, scan in zip(letters, scans)})


class InputGuard:
    def __init__(self, target: dict, stop: threading.Event):
        self.target, self.stop, self.held = target, stop, []

    def _send(self, key: str, up: bool = False):
        scan, extended = KEYS[key]
        item = INPUT(type=1, ki=KEYBDINPUT(0, scan, 0x0008 | (0x0001 if extended else 0) | (0x0002 if up else 0), 0, ED_SYNTHETIC_EXTRA_INFO))
        user.SendInput.argtypes = [W.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        if user.SendInput(1, ctypes.byref(item), ctypes.sizeof(INPUT)) != 1:
            raise OSError('Windows가 입력을 수락하지 않았습니다.')

    def move_mouse(self, dx: int, dy: int = 0) -> None:
        """Send one bounded relative mouse movement strictly to the retained foreground game."""
        dx_i = int(dx)
        dy_i = int(dy)
        if abs(dx_i) > 300 or abs(dy_i) > 300:
            raise ValueError('허용된 단일 마우스 미세 이동 범위를 초과했습니다.')
        if self.stop.is_set() or not same_process(self.target) or foreground_pid() != self.target['pid']:
            raise RuntimeError('중지·대상 변경·전경 변경으로 입력을 중단했습니다.')
        item = INPUT(type=0, mi=MOUSEINPUT(dx_i, dy_i, 0, 0x0001, 0, ED_SYNTHETIC_EXTRA_INFO))
        user.SendInput.argtypes = [W.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        if user.SendInput(1, ctypes.byref(item), ctypes.sizeof(INPUT)) != 1:
            raise OSError('Windows가 마우스 입력을 수락하지 않았습니다.')

    def press(self, key: str, modifiers: list[str] | None = None, seconds: float = 0.08):
        keys = [*(modifiers or []), key]
        if any(k not in KEYS for k in keys):
            raise ValueError('지원하지 않는 키 바인딩입니다. 입력하지 않았습니다.')
        if not 0 < seconds <= 2:
            raise ValueError('한 번의 키 유지 시간은 0초 초과 2초 이하입니다.')
        try:
            for item in keys:
                if self.stop.is_set() or not same_process(self.target) or foreground_pid() != self.target['pid']:
                    raise RuntimeError('중지·대상 변경·전경 변경으로 입력을 중단했습니다.')
                self._send(item)
                self.held.append(item)
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                if self.stop.wait(min(0.01, max(0, deadline - time.monotonic()))) or foreground_pid() != self.target['pid']:
                    raise RuntimeError('키 입력 도중 중지 또는 전경 변경을 감지했습니다.')
        finally:
            self.release_all()

    def release_all(self):
        errors = []
        failed = []
        for key in reversed(self.held):
            try:
                self._send(key, up=True)
            except OSError as error:
                errors.append(str(error))
                failed.append(key)
        self.held = list(reversed(failed))
        if errors:
            self.stop.set()
            raise OSError('; '.join(errors))


class HotkeyConflictError(RuntimeError):
    """Startup hotkeys are held by another program; the message is player-facing."""


def _hotkey_list(keys: list[str]) -> tuple[str, str, str]:
    combos = ', '.join(f'Ctrl+Alt+{key}' for key in keys)
    return combos, ('hotkeys' if len(keys) > 1 else 'hotkey'), ('are' if len(keys) > 1 else 'is')


def hotkey_conflict_message(keys: list[str]) -> str:
    """Startup cannot continue: the emergency stop key Ctrl+Alt+F12 is taken."""
    combos, noun, _verb = _hotkey_list(keys)
    return t(
        '다른 프로그램이 접근성 단축키 {keys}를 사용 중이라 접근성 안내를 시작할 수 없습니다. '
        '그래픽 드라이버 단축키(예: 인텔 그래픽 단축키) 같은 프로그램을 끄거나 단축키를 해제한 뒤 다시 시작하세요.',
        'Another program is using the accessibility {noun} {keys}, so announcements could not start. '
        'Turn off that program or its hotkeys, for example Intel graphics hotkeys, then start again.',
        keys=combos, noun=noun,
    )


def hotkey_unbound_message(keys: list[str]) -> str:
    """Startup continues, but some of Ctrl+Alt+F9 to F11 do not work."""
    combos, noun, verb = _hotkey_list(keys)
    return t(
        '다른 프로그램이 접근성 단축키 {keys}를 사용 중이라 이 단축키는 작동하지 않습니다. 다른 안내는 계속됩니다. '
        '다시 쓰려면 그래픽 드라이버 단축키(예: 인텔 그래픽 단축키) 같은 프로그램을 끄거나 단축키를 해제한 뒤 다시 시작하세요.',
        'Another program is using the accessibility {noun} {keys}, so {that} {verb} not working. '
        'Other announcements continue. To get {them} back, turn off that program or its hotkeys, '
        'for example Intel graphics hotkeys, then start again.',
        keys=combos, noun=noun, verb=verb,
        that='those keys' if len(keys) > 1 else 'that key', them='them' if len(keys) > 1 else 'it',
    )


ASSISTIVE_HOTKEYS = [(2, 0x78, 'F9'), (3, 0x79, 'F10'), (4, 0x7A, 'F11')]


class StopHotkey:
    """Registers Ctrl+Alt+F12 (emergency stop, required) and F9 to F11 (help, repeat, verbosity).

    F12 taken: startup fails and every taken key is named in ``error``.
    Only F9 to F11 taken: the free keys still work and ``warning`` names the rest.
    """

    def __init__(self, stop: threading.Event, command_queue=None):
        self.stop, self.ready, self.shutdown = stop, threading.Event(), threading.Event()
        self.command_queue = command_queue
        self.error: str | None = None
        self.warning: str | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        if os.name != 'nt':
            self.ready.set()
            return
        mods = 0x0002 | 0x0001 | 0x4000
        registered, taken = [], []
        if user.RegisterHotKey(None, 1, mods, 0x7B):
            registered.append(1)
        else:
            taken.append('F12')
        if self.command_queue is not None:
            # Try every key in one pass so the player hears all conflicts at once.
            for ident, key, name in ASSISTIVE_HOTKEYS:
                if user.RegisterHotKey(None, ident, mods, key):
                    registered.append(ident)
                else:
                    taken.append(name)
        if 'F12' in taken:
            self.error = hotkey_conflict_message([*taken[1:], 'F12'])
            for prior in registered:
                user.UnregisterHotKey(None, prior)
            self.ready.set()
            return
        if taken:
            self.warning = hotkey_unbound_message(taken)
        self.ready.set()
        try:
            msg = W.MSG()
            while not self.shutdown.wait(0.01):
                while user.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    if msg.message == 0x0312:
                        if msg.wParam == 1:
                            self.stop.set()
                        elif self.command_queue is not None:
                            command = {2: 'help', 3: 'repeat', 4: 'verbosity'}.get(msg.wParam)
                            if command:
                                self.command_queue.put(command)
        finally:
            for ident in registered:
                user.UnregisterHotKey(None, ident)

    def __enter__(self):
        self.thread.start()
        if not self.ready.wait(3) or self.error:
            self.shutdown.set()
            if self.error:
                raise HotkeyConflictError(self.error)
            raise RuntimeError('중지 단축키 초기화 시간 초과')
        return self

    def __exit__(self, *_):
        self.shutdown.set()
        self.thread.join(3)
