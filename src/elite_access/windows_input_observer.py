"""Non-consuming, single-cycle keyboard observer; no input injection API.

Only the owner thread installs/unhooks. Win32 is loaded lazily on start.
Callback foreground checks use a separately verified HWND, not a process query.
Silent hook removal and transient foreground/HWND ABA are not detectable here.
"""
from dataclasses import dataclass, asdict
from enum import Enum
import threading
import time

from .input_observation import InputEpochGate
from .process_control import _OwnerQueryAPI, _RunningOwnerResult, _RunningOwnerStage, _TerminalRecheck, _winerror
from .windows import ED_SYNTHETIC_EXTRA_INFO

# Returned only by the retained original-handle exit check.
OWNER_EXITED = object()
OWNER_STOPPING = object()


class _OwnerCheckFailure(Enum):
    CYCLE_CHANGED = 'cycle_changed'
    GAME_IDENTITY_MISMATCH = 'game_identity_mismatch'
    PROBE_HANDLE_CLOSED = 'probe_handle_closed'
    PROBE_WAIT_FAILED = 'probe_wait_failed'
    PROBE_EXIT_CODE_UNAVAILABLE = 'probe_exit_code_unavailable'
    PROBE_UNVERIFIED = 'probe_unverified'
    PROBE_IDENTITY_MISMATCH = 'probe_identity_mismatch'
    RUNNING_IDENTITY_UNVERIFIED = 'running_identity_unverified'
    EXIT_RECHECK_UNVERIFIED = 'exit_recheck_unverified'


class _OwnerExited(Exception):
    pass


class _OwnerStopping(Exception):
    pass


KEY_DOWN = {0x100, 0x104}
KEY_UP = {0x101, 0x105}
_KEY_EVENTS = frozenset(KEY_DOWN | KEY_UP)
_VK_MODIFIERS = frozenset({0x10, 0x11, 0x12, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5})
# Restrict neutral-state polling to standard keyboard VKs so held mouse buttons
# (0x01-0x06), gamepad virtual keys (0xC3-0xDA), or virtual HID keys cannot
# permanently block InputEpochGate._neutral.
_KEYBOARD_NEUTRAL_VKS: tuple[int, ...] = tuple(sorted({
    0x08, 0x09, 0x0D, 0x10, 0x11, 0x12, 0x1B,
    *range(0x20, 0x29), 0x2E,
    *range(0x30, 0x3A),
    *range(0x41, 0x5B),
    *range(0x60, 0x70),
    *range(0x70, 0x7C),
    *range(0xA0, 0xA6),
    *range(0xBA, 0xC1),
    *range(0xDB, 0xE0),
    0xE2,
}))
_EXIT_WAIT_NS = 250_000_000
_EXIT_POLL_SECONDS = .01
_EXIT_MAX_CHECKS = 26
_ERROR_INVALID_WINDOW_HANDLE = 1400
_ERROR_INVALID_HOOK_HANDLE = 1404


@dataclass(frozen=True)
class ObserverStopProof:
    hook_removed: bool
    callbacks_drained: bool
    thread_stopped: bool
    error: str | None = None

    @property
    def complete(self):
        return self.hook_removed and self.callbacks_drained and self.thread_stopped


class _WindowsAPI:
    _dword_ptr = None
    _kbd_struct = None
    _kbd_struct_ptr = None

    def __init__(self):
        import ctypes as C
        from ctypes import wintypes as W
        self.C, self.W = C, W
        self._dword_ptr = C.POINTER(W.DWORD)
        self.user = C.WinDLL('user32', use_last_error=True)
        self.kernel = C.WinDLL('kernel32', use_last_error=True)
        self.callback_type = C.WINFUNCTYPE(C.c_ssize_t, C.c_int, W.WPARAM, W.LPARAM)
        declarations = {
            'SetWindowsHookExW': ([C.c_int, self.callback_type, W.HINSTANCE, W.DWORD], W.HHOOK),
            'CallNextHookEx': ([W.HHOOK, C.c_int, W.WPARAM, W.LPARAM], C.c_ssize_t),
            'UnhookWindowsHookEx': ([W.HHOOK], W.BOOL),
            'GetForegroundWindow': ([], W.HWND),
            'GetWindowThreadProcessId': ([W.HWND, self._dword_ptr], W.DWORD),
            'GetAsyncKeyState': ([C.c_int], C.c_short),
            'PeekMessageW': ([C.POINTER(W.MSG), W.HWND, W.UINT, W.UINT, W.UINT], W.BOOL),
            'TranslateMessage': ([C.POINTER(W.MSG)], W.BOOL),
            'DispatchMessageW': ([C.POINTER(W.MSG)], C.c_ssize_t),
            'MsgWaitForMultipleObjectsEx': ([W.DWORD, C.POINTER(W.HANDLE), W.DWORD, W.DWORD, W.DWORD], W.DWORD),
        }
        for name, (args, result) in declarations.items():
            fn = getattr(self.user, name)
            fn.argtypes, fn.restype = args, result
        self.kernel.GetModuleHandleW.argtypes = [W.LPCWSTR]
        self.kernel.GetModuleHandleW.restype = W.HMODULE
        self.kernel.CreateEventW.argtypes = [W.LPVOID, W.BOOL, W.BOOL, W.LPCWSTR]
        self.kernel.CreateEventW.restype = W.HANDLE
        self.kernel.SetEvent.argtypes = [W.HANDLE]
        self.kernel.SetEvent.restype = W.BOOL
        self.kernel.CloseHandle.argtypes = [W.HANDLE]
        self.kernel.CloseHandle.restype = W.BOOL
        self._event_lock = threading.Lock()
        self._stop_event = self.kernel.CreateEventW(None, True, False, None)
        if not self._stop_event:
            raise self.C.WinError(self.C.get_last_error())
        self._event_array = (W.HANDLE * 1)(self._stop_event)
        self._ensure_kbd_struct_ptr()

    def _ensure_kbd_struct_ptr(self):
        ptr_type = self._kbd_struct_ptr
        if ptr_type is None:
            kbd = self._kbd_struct
            if kbd is None:
                class _KBDLLHOOKSTRUCT(self.C.Structure):
                    _fields_ = [
                        ('vkCode', self.W.DWORD),
                        ('scanCode', self.W.DWORD),
                        ('flags', self.W.DWORD),
                        ('time', self.W.DWORD),
                        ('dwExtraInfo', self.C.c_size_t),
                    ]
                kbd = _KBDLLHOOKSTRUCT
                self._kbd_struct = kbd
            ptr_type = self.C.POINTER(kbd)
            self._kbd_struct_ptr = ptr_type
        return ptr_type

    def install(self, callback):
        self.callback = self.callback_type(callback)
        hook = self.user.SetWindowsHookExW(13, self.callback, self.kernel.GetModuleHandleW(None), 0)
        if not hook:
            raise self.C.WinError(self.C.get_last_error())
        return hook

    def unhook(self, hook):
        if not self.user.UnhookWindowsHookEx(hook):
            raise self.C.WinError(self.C.get_last_error())

    def foreground(self):
        return int(self.user.GetForegroundWindow() or 0)

    def window_pid(self, hwnd):
        pid = self.W.DWORD()
        if not self.user.GetWindowThreadProcessId(hwnd, self.C.byref(pid)):
            err = self.C.get_last_error()
            if err in (0, _ERROR_INVALID_WINDOW_HANDLE):
                return 0
            raise self.C.WinError(err)
        return pid.value

    def neutral(self):
        # No values leave this expression. Called only while target foreground
        # was verified, then foreground/epoch are checked again before arming.
        return not any(self.user.GetAsyncKeyState(vk) & 0x8000 for vk in _KEYBOARD_NEUTRAL_VKS)

    def pressed_keyboard_vks(self):
        # Internal-only snapshot of keyboard VKs reporting the pressed bit (0x8000).
        # Never logged, serialized, or exposed outside WindowsInputObserver.
        return frozenset(
            vk for vk in _KEYBOARD_NEUTRAL_VKS
            if self.user.GetAsyncKeyState(vk) & 0x8000
        )

    def key(self, lparam):
        # Only vkCode is dereferenced, never characters/scans/flags/extra data.
        ptr_type = self._dword_ptr
        if ptr_type is None:
            ptr_type = self.C.POINTER(self.W.DWORD)
            self._dword_ptr = ptr_type
        return int(self.C.cast(lparam, ptr_type).contents.value)

    def is_own_synthetic(self, lparam):
        ptr_type = self._kbd_struct_ptr or self._ensure_kbd_struct_ptr()
        info = self.C.cast(lparam, ptr_type).contents
        return int(info.dwExtraInfo) == ED_SYNTHETIC_EXTRA_INFO

    def key_and_synthetic(self, lparam):
        ptr_type = self._kbd_struct_ptr or self._ensure_kbd_struct_ptr()
        info = self.C.cast(lparam, ptr_type).contents
        return int(info.vkCode), int(info.dwExtraInfo) == ED_SYNTHETIC_EXTRA_INFO

    def modifiers(self):
        alt = bool(self.user.GetAsyncKeyState(0x12) & 0x8000)
        ctrl = bool(self.user.GetAsyncKeyState(0x11) & 0x8000)
        shift = bool(self.user.GetAsyncKeyState(0x10) & 0x8000)
        return (alt, ctrl, shift)

    def alt_sides(self):
        left_alt = bool(self.user.GetAsyncKeyState(0xA4) & 0x8000)
        right_alt = bool(self.user.GetAsyncKeyState(0xA5) & 0x8000)
        return (left_alt, right_alt)

    def call_next(self, code, message, lparam):
        return self.user.CallNextHookEx(None, code, message, lparam)

    def pump(self):
        message = self.W.MSG()
        for _ in range(256):
            if not self.user.PeekMessageW(self.C.byref(message), None, 0, 0, 1):
                break
            if message.message == 0x12:
                raise RuntimeError('input_message_loop_quit')
            self.user.TranslateMessage(self.C.byref(message))
            self.user.DispatchMessageW(self.C.byref(message))

    def signal_stop(self):
        with self._event_lock:
            handle = self._stop_event
            if handle:
                self.kernel.SetEvent(handle)

    def wait_for_messages(self, timeout_s):
        timeout_ms = max(0, int(timeout_s * 1000))
        with self._event_lock:
            handle = self._stop_event
            if not handle:
                return
            handles = self._event_array
        # QS_ALLINPUT (0x04FF) | MWMO_INPUTAVAILABLE (0x0004): wake immediately
        # on any Win32 hook/input message or the manual-reset stop event.
        result = self.user.MsgWaitForMultipleObjectsEx(1, handles, timeout_ms, 0x04FF, 0x0004)
        if result == 0xFFFFFFFF:
            raise self.C.WinError(self.C.get_last_error())

    def close(self):
        with self._event_lock:
            handle = self._stop_event
            self._stop_event = None
        if handle:
            self.kernel.CloseHandle(handle)


class WindowsInputObserver:
    _OWNER_CHECK_INTERVAL_S = 0.25
    STUCK_VK_GRACE_SECONDS = 0.75

    def __init__(self, context, owned_handle, *, owner_check, stop,
                 owner_exit_check=None, dashboard_gate=None,
                 _api_factory=_WindowsAPI, _clock_ns=time.perf_counter_ns,
                 _mono=time.monotonic):
        self.context, self.owned_handle = context, owned_handle
        self.gate = InputEpochGate(context, owned_handle, clock_ns=_clock_ns)
        self._owner_check, self._host_stop = owner_check, stop
        self._owner_exit_check, self._clock_ns = owner_exit_check, _clock_ns
        self._mono = _mono
        self._dashboard_gate = dashboard_gate
        self._api_factory = _api_factory
        self._api = self._hook = self._thread = None
        self._bound_api = None
        self._api_key_and_synthetic = None
        self._api_is_own_synthetic = None
        self._api_modifiers = None
        self._api_alt_sides = None
        self._api_pressed_keyboard_vks = None
        self._neutral_lock = threading.Lock()
        self._stuck_neutral_vks: set[int] = set()
        self._neutral_vk_since: dict[int, float] = {}
        self._neutral_ignored_vks_count: int = 0
        self._target_hwnd = 0
        self._last_owner_ok_mono = 0.0
        self._last_sampled_hwnd = None
        self._last_sampled_active = False
        self._shutdown = threading.Event()
        self._started = threading.Event()
        self._callbacks = 0
        self._callback_lock = threading.Lock()
        self._error = self._cleanup_error = None
        self._owner_exit_verified = False
        self._owner_exit_transition = None
        self._stop_observed = False
        self._error_detail = None
        self._owner_check_failure = None
        self._stage = 'not_started'

    def _bind_api_callables(self, api):
        self._bound_api = api
        key_and_synth = getattr(api, 'key_and_synthetic', None)
        self._api_key_and_synthetic = key_and_synth if callable(key_and_synth) else None
        own_synth = getattr(api, 'is_own_synthetic', None)
        self._api_is_own_synthetic = own_synth if callable(own_synth) else None
        mod_fn = getattr(api, 'modifiers', None)
        self._api_modifiers = mod_fn if callable(mod_fn) else None
        alt_fn = getattr(api, 'alt_sides', None)
        self._api_alt_sides = alt_fn if callable(alt_fn) else None
        pressed_fn = getattr(api, 'pressed_keyboard_vks', None)
        self._api_pressed_keyboard_vks = pressed_fn if callable(pressed_fn) else None

    def _clear_neutral_tracking(self, *, keep_non_modifier_stuck: bool = False) -> None:
        with self._neutral_lock:
            self._neutral_vk_since.clear()
            if keep_non_modifier_stuck:
                self._stuck_neutral_vks.difference_update(_VK_MODIFIERS)
            else:
                self._stuck_neutral_vks.clear()
            self._neutral_ignored_vks_count = len(self._stuck_neutral_vks)

    def _note_live_hook_vk(self, vk: int) -> None:
        with self._neutral_lock:
            self._stuck_neutral_vks.discard(vk)
            self._neutral_vk_since.pop(vk, None)
            self._neutral_ignored_vks_count = len(self._stuck_neutral_vks)

    def _evaluate_neutral_vks(self, down: frozenset[int], now_mono: float) -> bool:
        with self._neutral_lock:
            self._stuck_neutral_vks.intersection_update(down)
            for vk in tuple(self._neutral_vk_since):
                if vk not in down:
                    self._neutral_vk_since.pop(vk, None)
            blocking = down - self._stuck_neutral_vks
            if not blocking:
                self._neutral_vk_since.clear()
                self._neutral_ignored_vks_count = len(self._stuck_neutral_vks)
                return True
            newly_stuck = []
            for vk in blocking:
                first = self._neutral_vk_since.get(vk)
                if first is None:
                    self._neutral_vk_since[vk] = now_mono
                elif (now_mono - first) >= self.STUCK_VK_GRACE_SECONDS:
                    newly_stuck.append(vk)
            if newly_stuck:
                self._stuck_neutral_vks.update(newly_stuck)
                for vk in newly_stuck:
                    self._neutral_vk_since.pop(vk, None)
            self._neutral_ignored_vks_count = len(self._stuck_neutral_vks)
            if not (down - self._stuck_neutral_vks):
                self._neutral_vk_since.clear()
                return True
            return False

    def _signal_api_stop(self):
        api = self._api
        signal = getattr(api, 'signal_stop', None)
        if callable(signal):
            try:
                signal()
            except BaseException:
                pass

    def _wait_loop(self, timeout_s):
        if self._shutdown.is_set() or self._host_stop.is_set():
            return
        wait_fn = getattr(self._api, 'wait_for_messages', None)
        if callable(wait_fn):
            wait_fn(timeout_s)
        else:
            self._shutdown.wait(timeout_s)

    def _fail(self, reason, *, stage=None, error=None):
        # Retain only fixed stage/reason codes and a numeric Win32 code. Never
        # serialize arbitrary exception text, key data or window information.
        if self._error is None:
            self._error = reason
            detail = {'stage': stage, 'exception_type': None, 'reason': None, 'winerror': None}
            if error is not None:
                name = type(error).__name__
                detail['exception_type'] = name if type(error).__module__ == 'builtins' and name in (
                    'RuntimeError', 'OSError', 'PermissionError', 'FileNotFoundError',
                    'ValueError', 'TypeError', 'KeyboardInterrupt', 'SystemExit') else 'Other'
                if type(error) is RuntimeError and len(error.args) == 1 and type(error.args[0]) is str and error.args[0] in (
                        'input_original_owner_changed', 'input_message_loop_quit',
                        'input_cycle_not_bindable', 'input_clock_invalid'):
                    detail['reason'] = error.args[0]
                if stage in ('initial_owner', 'sample_owner') and detail['reason'] == 'input_original_owner_changed':
                    failure = self._owner_check_failure
                    if type(failure) is _OwnerCheckFailure:
                        detail['owner_check_failure'] = failure.value
                    elif (type(failure) is _RunningOwnerResult and type(failure.stage) is _RunningOwnerStage
                            and type(failure.terminal_recheck) is _TerminalRecheck):
                        detail.update(owner_check_failure=_OwnerCheckFailure.RUNNING_IDENTITY_UNVERIFIED.value,
                                      owner_identity_stage=failure.stage.value,
                                      owner_identity_winerror=_winerror(failure.winerror),
                                      owner_terminal_recheck=failure.terminal_recheck.value,
                                      owner_terminal_winerror=_winerror(failure.terminal_winerror))
                        if type(failure.failed_numeric_api) is _OwnerQueryAPI:
                            detail['owner_failed_numeric_api'] = failure.failed_numeric_api.value
                try:
                    winerror = getattr(error, 'winerror', None)
                    if type(winerror) is int and 0 <= winerror <= 0xffffffff:
                        detail['winerror'] = winerror
                except BaseException:
                    pass
            self._error_detail = detail
        if self._dashboard_gate is not None:
            self._dashboard_gate.force_close()
        self._clear_neutral_tracking(keep_non_modifier_stuck=False)
        self.gate.fail(self._error)
        self._shutdown.set()
        self._signal_api_stop()

    def _callback(self, code, message, lparam):
        with self._callback_lock:
            self._callbacks += 1
        consumed = False
        try:
            if code == 0 and message in _KEY_EVENTS:
                api = self._api
                if api is not self._bound_api:
                    self._bind_api_callables(api)
                hwnd = api.foreground()
                if not self._target_hwnd or hwnd != self._target_hwnd:
                    self.gate.foreground(False)
                    self._clear_neutral_tracking(keep_non_modifier_stuck=True)
                    if self._dashboard_gate is not None:
                        self._dashboard_gate.force_close()
                else:
                    if self._api_key_and_synthetic is not None:
                        vk, own_synthetic = self._api_key_and_synthetic(lparam)
                        own_synthetic = bool(own_synthetic)
                    else:
                        vk = api.key(lparam)
                        own_synth_fn = self._api_is_own_synthetic
                        own_synthetic = bool(own_synth_fn(lparam)) if own_synth_fn is not None else False
                    is_down = message in KEY_DOWN
                    if not own_synthetic:
                        self._note_live_hook_vk(vk)
                    if self._dashboard_gate is not None and not own_synthetic:
                        if not is_down or vk in _VK_MODIFIERS:
                            live_mods = None
                            live_alts = None
                        else:
                            mod_fn = self._api_modifiers
                            live_mods = mod_fn() if mod_fn is not None else None
                            alt_fn = self._api_alt_sides
                            if alt_fn is None:
                                live_alts = None
                            elif live_mods is not None and not live_mods[0]:
                                live_alts = (False, False)
                            else:
                                live_alts = alt_fn()
                        consumed = bool(self._dashboard_gate.handle_key(
                            vk, is_down, live_modifiers=live_mods, alt_sides=live_alts,
                        ))
                    if not consumed and not own_synthetic:
                        self.gate.event(vk, is_down)
                    elif consumed and not is_down and not own_synthetic:
                        self.gate.release_held(vk)
        except BaseException as error:
            # ctypes callbacks must never unwind across the native ABI. Always
            # forward even when observation failed; never call output here.
            consumed = False
            self._fail('input_callback_failed', stage='callback_observation', error=error)
        try:
            if consumed:
                return 1
            return self._api.call_next(code, message, lparam)
        except BaseException as error:
            self._fail('input_forward_failed', stage='callback_forward', error=error)
            return 0  # No nonzero suppression on an API failure.
        finally:
            with self._callback_lock:
                self._callbacks -= 1

    def output_ready(self, *, allow_held: bool = False):
        # A separate delivery-time HWND check narrows the polling gap. It is
        # still not atomic with NVDA or proof of intervening foreground ABA.
        gate_ok = (
            self.gate.can_observe_ui
            if (allow_held and hasattr(self.gate, 'can_observe_ui'))
            else self.gate.can_observe
        )
        try:
            if (not gate_ok() or self._hook is None
                    or self._thread is None or not self._thread.is_alive()):
                return False
            if not self._target_hwnd or self._api.foreground() != self._target_hwnd:
                self.gate.foreground(False)
                self._clear_neutral_tracking(keep_non_modifier_stuck=True)
                return False
            return gate_ok()
        except Exception as error:
            self._fail('input_delivery_foreground_failed', stage='delivery_foreground', error=error)
            return False

    def _read_owner(self):
        self._owner_check_failure = None
        owner = self._owner_check(self.context, self.owned_handle)
        if type(owner) in (_OwnerCheckFailure, _RunningOwnerResult):
            self._owner_check_failure = owner
        return owner

    @property
    def owner_exit_transition(self):
        transition = self._owner_exit_transition
        return None if transition is None else dict(transition)

    def _await_owner_exit(self, first):
        # Revoke the cycle before another owner query. The hook continues to
        # forward messages while this thread waits, without reading key data.
        self.gate.stop()
        self._target_hwnd = 0
        started = self._clock_ns()
        if type(started) is not int or started < 0:
            raise RuntimeError('input_clock_invalid')
        deadline = started + _EXIT_WAIT_NS
        now = started
        transition = {'status': 'pending', 'started_ns': started,
                      'first_stage': first.stage.value, 'first_winerror': first.winerror,
                      'first_terminal_recheck': first.terminal_recheck.value}
        self._owner_exit_transition = transition
        outcome = {'status': 'failed'}
        try:
            for _ in range(_EXIT_MAX_CHECKS):
                if self._shutdown.is_set() or self._host_stop.is_set():
                    outcome = {'status': 'stopped'}
                    raise _OwnerStopping()
                now = self._clock_ns()
                if type(now) is not int or not started <= now < deadline:
                    break
                result = self._owner_exit_check(self.context, self.owned_handle)
                if result is OWNER_STOPPING:
                    outcome = {'status': 'stopped'}
                    raise _OwnerStopping()
                now = self._clock_ns()
                if self._shutdown.is_set() or self._host_stop.is_set():
                    outcome = {'status': 'stopped'}
                    raise _OwnerStopping()
                if type(now) is not int or not started <= now < deadline:
                    break
                if type(result) is _RunningOwnerResult and result.exit_verified:
                    outcome = {'status': 'verified', 'exit_code': result.exit_code}
                    raise _OwnerExited()
                if type(result) is not _RunningOwnerResult or not result.exit_pending:
                    outcome = {'status': 'recheck_rejected'}
                    if type(result) is _OwnerCheckFailure:
                        outcome['failure'] = result.value
                    elif type(result) is _RunningOwnerResult:
                        outcome.update(stage=result.stage.value, winerror=_winerror(result.winerror),
                                       terminal_recheck=result.terminal_recheck.value,
                                       terminal_winerror=_winerror(result.terminal_winerror))
                    raise RuntimeError('input_original_owner_changed')
                self._api.pump()
                self._wait_loop(min(_EXIT_POLL_SECONDS, (deadline - now) / 1_000_000_000))
            outcome = {'status': 'expired'}
            raise RuntimeError('input_original_owner_changed')
        finally:
            finished = {**transition, **outcome}
            if type(now) is int and now >= started:
                finished['last_clock_sample_ns'] = now
            self._owner_exit_transition = finished

    def _check_owner_in_sample(self):
        self._stage = 'sample_owner'
        owner = self._read_owner()
        if owner is OWNER_EXITED and self._started.is_set():
            raise _OwnerExited()
        if owner is OWNER_STOPPING and self._started.is_set():
            raise _OwnerStopping()
        if (self._started.is_set() and self._owner_exit_check is not None
                and type(owner) is _RunningOwnerResult and owner.exit_pending):
            self._await_owner_exit(owner)
        if owner is not True:
            raise RuntimeError('input_original_owner_changed')

    def _sample(self):
        now_mono = self._mono()
        owner_checked = False
        if (not self._started.is_set() or self._last_owner_ok_mono == 0.0
                or (now_mono - self._last_owner_ok_mono) >= self._OWNER_CHECK_INTERVAL_S):
            self._check_owner_in_sample()
            self._last_owner_ok_mono = now_mono
            owner_checked = True
        self._stage = 'sample_foreground'
        hwnd = self._api.foreground()
        hwnd_changed = (hwnd != self._last_sampled_hwnd)
        if hwnd_changed and not owner_checked:
            self._check_owner_in_sample()
            self._last_owner_ok_mono = now_mono
            owner_checked = True
            self._stage = 'sample_foreground'
            hwnd = self._api.foreground()
            hwnd_changed = (hwnd != self._last_sampled_hwnd)
        if hwnd_changed or owner_checked:
            self._stage = 'sample_window_pid'
            if hwnd:
                try:
                    pid = self._api.window_pid(hwnd)
                except OSError as error:
                    if _winerror(getattr(error, 'winerror', None)) != _ERROR_INVALID_WINDOW_HANDLE:
                        raise
                    pid = 0
                active = bool(pid and pid == self.context.pid)
                self._last_sampled_hwnd = None if pid == 0 else hwnd
            else:
                active = False
                self._last_sampled_hwnd = hwnd
            self._last_sampled_active = active
        else:
            active = self._last_sampled_active
        target = hwnd if active else 0
        self._stage = 'sample_gate'
        if target != self._target_hwnd:
            self.gate.foreground(False)
            self._clear_neutral_tracking(keep_non_modifier_stuck=True)
            if self._dashboard_gate is not None:
                self._dashboard_gate.force_close()
            self._target_hwnd = target
        self.gate.foreground(active)
        if active and self.gate.needs_neutral():
            epoch = self.gate.status()['epoch']
            self._stage = 'sample_neutral'
            if self._api_pressed_keyboard_vks is not None:
                down = frozenset(self._api_pressed_keyboard_vks())
                neutral = self._evaluate_neutral_vks(down, now_mono)
            else:
                neutral = bool(self._api.neutral())
            if (neutral and hwnd == self._api.foreground()
                    and epoch == self.gate.status()['epoch']):
                self.gate.arm_neutral(epoch)
        elif (active and self._neutral_ignored_vks_count
              and self._api_pressed_keyboard_vks is not None):
            # Only poll when a VK is already suppressed so normal gameplay incurs
            # zero extra GetAsyncKeyState calls; auto-clears once the VK unsticks.
            down = frozenset(self._api_pressed_keyboard_vks())
            with self._neutral_lock:
                self._stuck_neutral_vks.intersection_update(down)
                self._neutral_ignored_vks_count = len(self._stuck_neutral_vks)

    def _run(self):
        try:
            self._stage = 'api_create'
            self._api = self._api_factory()
            self._bind_api_callables(self._api)
            self._stage = 'initial_owner'
            if self._read_owner() is not True:
                raise RuntimeError('input_original_owner_changed')
            self._stage = 'hook_install'
            self._hook = self._api.install(self._callback)
            self._stage = 'gate_bind'
            self.gate.bind()
            self._sample()
            self._started.set()
            while not self._shutdown.is_set() and not self._host_stop.is_set():
                self._stage = 'message_pump'
                self._api.pump()
                self._sample()
                wait_s = 0.02 if (self._target_hwnd and self.gate.needs_neutral()) else 0.05
                self._stage = 'message_wait'
                self._wait_loop(wait_s)
        except _OwnerExited:
            self._owner_exit_verified = True
        except _OwnerStopping:
            self._stop_observed = True
        except BaseException as error:
            self._fail('input_observer_' + type(error).__name__, stage=self._stage, error=error)
        finally:
            self._clear_neutral_tracking(keep_non_modifier_stuck=False)
            self.gate.stop()
            self._started.set()
            # Keep the original thread, hook and callback alive after failed
            # unhook; pump the chain and retry instead of claiming cleanup.
            while self._hook is not None:
                try:
                    self._api.unhook(self._hook)
                    self._hook = None
                    self._cleanup_error = None
                except BaseException as error:
                    if (isinstance(error, OSError)
                            and _winerror(getattr(error, 'winerror', None)) == _ERROR_INVALID_HOOK_HANDLE):
                        # ERROR_INVALID_HOOK_HANDLE (1404): hook was already removed by the OS.
                        self._hook = None
                        self._cleanup_error = None
                        break
                    self._cleanup_error = 'input_unhook_' + type(error).__name__
                    try:
                        self._api.pump()
                    except BaseException:
                        pass
                    time.sleep(.05)
            if self._dashboard_gate is not None:
                self._dashboard_gate.force_close()
            close_fn = getattr(self._api, 'close', None)
            if callable(close_fn):
                try:
                    close_fn()
                except BaseException:
                    pass

    def start(self):
        if self._thread is not None:
            raise RuntimeError('input_observer_single_cycle_only')
        self._thread = threading.Thread(target=self._run, name='elite-input-observer', daemon=True)
        self._thread.start()
        if not self._started.wait(.5):
            self._fail('input_observer_start_timeout', stage='start_wait')
        return self.status()

    def stop(self, timeout=.1):
        if self._dashboard_gate is not None:
            self._dashboard_gate.force_close()
        self._clear_neutral_tracking(keep_non_modifier_stuck=False)
        self.gate.stop()
        self._shutdown.set()
        self._signal_api_stop()
        if self._thread is not None:
            self._thread.join(timeout)
        with self._callback_lock:
            drained = self._callbacks == 0
        return ObserverStopProof(self._hook is None, drained,
            self._thread is None or not self._thread.is_alive(), self._cleanup_error)

    def status(self):
        return {**self.gate.status(), 'installed': self._hook is not None,
            'worker_alive': bool(self._thread and self._thread.is_alive()),
            'error': self._error or self.gate.status()['error'],
            'cleanup_error': self._cleanup_error,
            'owner_exit_verified': self._owner_exit_verified,
            'owner_exit_transition': self.owner_exit_transition,
            'neutral_ignored_vks_count': self._neutral_ignored_vks_count,
            'stop_race_observed': self._stop_observed, 'error_detail': self._error_detail}
