from dataclasses import replace
import threading
import unittest
from unittest.mock import patch

from elite_access.input_observation import InputEpochGate
from elite_access.windows_input_observer import WindowsInputObserver
from elite_access.product_provider import ProductContext
from input_fakes import Clock, FakeAPI, wait_for

CONTEXT = ProductContext('a' * 64, 'observer-fixture', 1, 11, 123, 'C:/fake/game.exe')


class GateTests(unittest.TestCase):
    def setUp(self):
        self.clock, self.owner = Clock(), object()
        self.gate = InputEpochGate(CONTEXT, self.owner, clock_ns=self.clock)
        self.gate.bind()
        self.gate.foreground(True, neutral=True)

    def stamp(self):
        self.clock.advance()
        return self.gate.stamp(CONTEXT, self.owner, self.clock())

    def test_equal_tick_preinput_and_cross_owner_cannot_output(self):
        self.assertIsNone(self.gate.stamp(CONTEXT, self.owner, self.clock()))
        self.clock.advance()
        self.assertIsNone(self.gate.stamp(replace(CONTEXT), self.owner, self.clock()))
        self.assertIsNone(self.gate.stamp(CONTEXT, object(), self.clock()))
        self.assertIsNone(self.gate.stamp(CONTEXT, self.owner, float(self.clock())))
        self.assertTrue(self.gate.current(self.stamp()))

    def test_down_repeat_up_invalidates_and_requires_new_start(self):
        old = self.stamp()
        self.clock.advance()
        self.gate.event(65, True)
        self.assertFalse(self.gate.current(old))
        self.assertIsNone(self.stamp())
        epoch = self.gate.status()['epoch']
        self.gate.event(65, True)
        self.assertEqual(self.gate.status()['epoch'], epoch + 1)
        self.clock.advance()
        self.gate.event(65, False)
        self.assertIsNone(self.gate.stamp(CONTEXT, self.owner, self.clock()))
        self.assertTrue(self.gate.current(self.stamp()))

    def test_missing_up_and_multiple_keys_remain_held(self):
        self.gate.event(65, True)
        self.gate.event(66, True)
        self.gate.event(65, False)
        self.assertIsNone(self.stamp())
        self.gate.foreground(True, neutral=True)
        self.assertIsNone(self.stamp())  # sampling cannot clear a missing up.
        self.gate.event(66, False)
        self.assertTrue(self.gate.current(self.stamp()))

    def test_foreground_loss_and_regain_require_neutral_and_new_fence(self):
        old = self.stamp()
        self.gate.foreground(False)
        epoch = self.gate.status()['epoch']
        self.gate.event(65, True)  # other-app key is not retained.
        self.assertEqual(self.gate.status()['epoch'], epoch)
        self.assertFalse(self.gate.current(old))
        self.gate.foreground(True)
        self.assertIsNone(self.stamp())
        self.gate.foreground(True, neutral=True)
        self.assertTrue(self.gate.current(self.stamp()))

    def test_failure_stop_and_new_cycle_never_reuse_stamp(self):
        old = self.stamp()
        other = InputEpochGate(CONTEXT, self.owner, clock_ns=self.clock)
        other.bind(); other.foreground(True, neutral=True)
        self.assertFalse(other.current(old))
        self.gate.fail('fake_failure')
        self.assertFalse(self.gate.current(old))
        self.gate.stop()
        with self.assertRaises(RuntimeError):
            self.gate.bind()

    def test_clock_regression_or_exception_fails_closed(self):
        old = self.stamp()
        self.clock.value = 0
        with self.assertRaises(RuntimeError):
            self.gate.event(65, True)
        self.assertFalse(self.gate.current(old))
        self.assertFalse(self.gate.can_observe())


class ObserverTests(unittest.TestCase):
    def setUp(self):
        self.api, self.owner, self.clock = FakeAPI(), object(), Clock()
        self.host_stop = threading.Event()
        self.valid = True
        self.checks = []
        def check(context, owner):
            self.checks.append(threading.get_ident())
            return context is CONTEXT and owner is self.owner and self.valid
        self.observer = WindowsInputObserver(CONTEXT, self.owner, owner_check=check,
            stop=self.host_stop, _api_factory=lambda: self.api, _clock_ns=self.clock)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.api.remove_allowed.set()
        self.observer.stop(1)

    def test_lazy_factory_and_same_thread_install_unhook(self):
        self.assertIsNone(self.observer._api)
        self.observer.start()
        self.assertTrue(self.observer.gate.can_observe())
        proof = self.observer.stop(1)
        self.assertTrue(proof.complete)
        tids = [call[1] for call in self.api.calls if call[0] in {'install', 'unhook'}]
        self.assertEqual(len(set(tids)), 1)
        self.assertNotEqual(tids[0], threading.get_ident())
        with self.assertRaises(RuntimeError):
            self.observer.start()

    def test_negative_code_forwarded_without_key_or_foreground_query(self):
        self.observer._api = self.api
        self.assertEqual(self.observer._callback(-1, 0x100, object()), 73)
        self.assertEqual([c[0] for c in self.api.calls], ['next'])

    def test_normal_system_injected_repeat_and_up_all_forward(self):
        self.observer.start()
        initial = self.observer.gate.status()['epoch']
        checks = len(self.checks)
        for message in [0x100, 0x100, 0x101, 0x104, 0x105]:
            self.clock.advance()
            self.assertEqual(self.api.callback(0, message, 65), 73)
        self.assertEqual(self.observer.gate.status()['epoch'], initial + 5)
        self.assertEqual(len(self.checks), checks)  # no owner query in callback.
        self.assertEqual(len([c for c in self.api.calls if c[0] == 'next']), 5)
        # Injected flags are never read or filtered: the callback consumes only
        # the vkCode DWORD, so the identical event path includes injected keys.

    def test_other_foreground_does_not_dereference_key_payload(self):
        self.observer.start()
        self.api.hwnd = 99
        self.assertEqual(self.api.callback(0, 0x100, object()), 73)
        self.assertFalse(self.observer.gate.can_observe())
        self.assertFalse(any(c[0] == 'key' for c in self.api.calls))

    def test_callback_error_still_forwards_and_revokes(self):
        self.observer.start()
        with patch.object(self.api, 'key', side_effect=KeyboardInterrupt):
            self.assertEqual(self.api.callback(0, 0x100, 65), 73)
        self.assertFalse(self.observer.gate.can_observe())
        self.assertEqual(self.observer.status()['error'], 'input_callback_failed')

    def test_install_and_message_loop_failure_cleanup(self):
        self.api.fail_install = True
        self.observer.start()
        self.assertTrue(self.observer.stop(1).complete)
        self.assertFalse(self.observer.gate.can_observe())
        self.assertTrue(self.observer.status()['error'])

    def test_unhook_failure_retains_thread_callback_until_retry(self):
        self.observer.start()
        self.api.fail_unhook = True
        proof = self.observer.stop(.08)
        self.assertFalse(proof.complete)
        self.assertFalse(proof.hook_removed)
        self.assertTrue(self.observer._thread.is_alive())
        self.assertIsNotNone(self.api.callback)
        self.api.remove_allowed.set()
        self.assertTrue(self.observer.stop(1).complete)

    def test_original_owner_loss_and_host_stop_revoke(self):
        self.observer.start()
        self.valid = False
        wait_for(lambda: self.observer.status()['error'] is not None)
        self.assertFalse(self.observer.gate.can_observe())
        self.assertTrue(self.observer.stop(1).complete)

    def test_delivery_checks_actual_foreground_without_waiting_for_poll(self):
        self.observer.start()
        self.assertTrue(self.observer.output_ready())
        self.api.hwnd = 99
        self.assertFalse(self.observer.output_ready())
        self.assertFalse(self.observer.gate.can_observe())

    def test_message_loop_failure_and_host_stop_cleanup(self):
        self.observer.start()
        self.api.fail_pump = True
        wait_for(lambda: self.observer.status()['error'] is not None)
        self.assertTrue(self.observer.stop(1).complete)

    def test_inflight_callback_retained_after_unhook_until_forward_returns(self):
        self.observer.start()
        entered, release = threading.Event(), threading.Event()
        original = self.api.call_next
        def held(*args):
            entered.set()
            release.wait(1)
            return original(*args)
        with patch.object(self.api, 'call_next', side_effect=held):
            callback = threading.Thread(target=lambda: self.api.callback(-1, 0x100, 65))
            callback.start()
            self.assertTrue(entered.wait(1))
            proof = self.observer.stop(.05)
            self.assertFalse(proof.complete)
            self.assertFalse(proof.callbacks_drained)
            release.set()
            callback.join(1)
            self.assertTrue(self.observer.stop(1).complete)

    def test_raw_keyboard_layout_ignores_injected_flags_and_scan_payload(self):
        import ctypes as C
        from ctypes import wintypes as W
        from elite_access.windows_input_observer import _WindowsAPI
        api = _WindowsAPI.__new__(_WindowsAPI)  # no WinDLL or actual OS call.
        api.C, api.W = C, W
        class Raw(C.Structure):
            _fields_ = [('vk', W.DWORD), ('scan', W.DWORD), ('flags', W.DWORD),
                        ('time', W.DWORD), ('extra', C.c_size_t)]
        for flags in (0, 0x10, 0x12, 0x90):
            raw = Raw(65, 0xdead, flags, 0xffffffff, 0x1234)
            self.assertEqual(api.key(C.addressof(raw)), 65)

    def test_game_window_change_rearms_epoch_and_requires_neutral(self):
        self.observer.start()
        old_epoch = self.observer.gate.status()['epoch']
        self.api.hwnd = 11
        self.api.is_neutral = False
        wait_for(lambda: self.observer._target_hwnd == 11)
        self.assertFalse(self.observer.output_ready())
        self.assertGreater(self.observer.gate.status()['epoch'], old_epoch)
        self.api.is_neutral = True
        wait_for(self.observer.output_ready)

    def test_neutral_sample_with_intervening_event_cannot_arm(self):
        self.observer.start()
        self.observer.gate.foreground(False)
        self.observer.gate.foreground(True)
        epoch = self.observer.gate.status()['epoch']
        self.observer.gate.event(65, True)
        self.assertFalse(self.observer.gate.arm_neutral(epoch))
        self.assertFalse(self.observer.gate.arm_neutral(self.observer.gate.status()['epoch']))
        self.observer.gate.event(65, False)
        self.assertTrue(self.observer.gate.arm_neutral(self.observer.gate.status()['epoch']))

    def test_stop_signal_closes_without_owner_reacquisition(self):
        self.observer.start()
        self.host_stop.set()
        wait_for(lambda: not self.observer._thread.is_alive())
        self.assertFalse(self.observer.output_ready())
        self.assertTrue(self.observer.stop(1).complete)

    def test_dashboard_gate_skips_modifiers_and_alt_sides_when_unneeded(self):
        from elite_access.dashboard_input import DashboardKeyGate, _VK_MODIFIERS as DASH_MODS
        from elite_access import windows_input_observer as wio

        self.assertEqual(wio._VK_MODIFIERS, DASH_MODS)
        self.assertEqual(wio._KEY_EVENTS, frozenset({0x100, 0x101, 0x104, 0x105}))

        class _ModCountingAPI(FakeAPI):
            def __init__(self):
                super().__init__()
                self.mod_state = (False, False, False)
                self.alt_state = (False, False)
                self.mod_calls = 0
                self.alt_calls = 0

            def modifiers(self):
                self.mod_calls += 1
                return self.mod_state

            def alt_sides(self):
                self.alt_calls += 1
                return self.alt_state

        api = _ModCountingAPI()
        gate = DashboardKeyGate()
        obs = WindowsInputObserver(
            CONTEXT, self.owner,
            owner_check=lambda _c, _h: True,
            stop=threading.Event(),
            dashboard_gate=gate,
            _api_factory=lambda: api,
            _clock_ns=self.clock,
        )
        obs.start()
        self.addCleanup(lambda: obs.stop(1))

        # KEY_UP and modifier keys must never query modifiers() or alt_sides().
        self.clock.advance()
        self.assertEqual(api.callback(0, 0x101, ord('A')), 73)
        for mod_vk in (0xA4, 0xA2, 0xA0):
            self.clock.advance()
            self.assertEqual(api.callback(0, 0x100, mod_vk), 73)
            self.clock.advance()
            self.assertEqual(api.callback(0, 0x101, mod_vk), 73)
        self.assertEqual((api.mod_calls, api.alt_calls), (0, 0))

        # Inject stale Left Alt down without up; live_modifiers says Alt is False,
        # so alt_sides() is skipped and (False, False) prevents stale hotkey firing.
        self.clock.advance()
        api.callback(0, 0x100, 0xA4)
        self.clock.advance()
        self.assertEqual(api.callback(0, 0x100, ord('S')), 73)
        self.assertEqual((api.mod_calls, api.alt_calls), (1, 0))
        self.assertTrue(gate.commands.empty())

        # Alt KEY_DOWN queries both modifiers() and alt_sides() and triggers Left Alt+S.
        api.mod_state = (True, False, False)
        api.alt_state = (True, False)
        self.clock.advance()
        self.assertEqual(api.callback(0, 0x100, ord('S')), 1)
        self.assertEqual((api.mod_calls, api.alt_calls), (2, 1))
        self.assertEqual(gate.commands.get_nowait(), 'hud:speed')

        # Subsequent KEY_UP is consumed without querying modifiers() or alt_sides().
        self.clock.advance()
        self.assertEqual(api.callback(0, 0x101, ord('S')), 1)
        self.assertEqual((api.mod_calls, api.alt_calls), (2, 1))

    def test_windows_api_caches_pointers_and_uses_key_and_synthetic(self):
        import ctypes as C
        from ctypes import wintypes as W
        from elite_access.windows import ED_SYNTHETIC_EXTRA_INFO
        from elite_access.windows_input_observer import _WindowsAPI

        api = _WindowsAPI.__new__(_WindowsAPI)
        api.C, api.W = C, W
        class Raw(C.Structure):
            _fields_ = [('vk', W.DWORD), ('scan', W.DWORD), ('flags', W.DWORD),
                        ('time', W.DWORD), ('extra', C.c_size_t)]
        normal = Raw(65, 0, 0, 0, 0)
        synth = Raw(66, 0, 0, 0, ED_SYNTHETIC_EXTRA_INFO)
        self.assertEqual(api.key(C.addressof(normal)), 65)
        dword_ptr = api._dword_ptr
        self.assertEqual(api.key(C.addressof(synth)), 66)
        self.assertIs(api._dword_ptr, dword_ptr)
        self.assertEqual(api.key_and_synthetic(C.addressof(normal)), (65, False))
        kbd_ptr = api._kbd_struct_ptr
        self.assertEqual(api.key_and_synthetic(C.addressof(synth)), (66, True))
        self.assertIs(api._kbd_struct_ptr, kbd_ptr)

        class _CombinedAPI(FakeAPI):
            def __init__(self):
                super().__init__()
                self.combined_calls = 0

            def key(self, value):
                raise AssertionError('key() should not be called when key_and_synthetic exists')

            def key_and_synthetic(self, value):
                self.combined_calls += 1
                return value

        comb = _CombinedAPI()
        obs = WindowsInputObserver(
            CONTEXT, self.owner,
            owner_check=lambda _c, _h: True,
            stop=threading.Event(),
            _api_factory=lambda: comb,
            _clock_ns=self.clock,
        )
        obs.start()
        self.addCleanup(lambda: obs.stop(1))
        epoch_before = obs.gate.status()['epoch']
        self.clock.advance()
        self.assertEqual(comb.callback(0, 0x100, (65, True)), 73)
        self.assertEqual(obs.gate.status()['epoch'], epoch_before)
        self.clock.advance()
        self.assertEqual(comb.callback(0, 0x100, (65, False)), 73)
        self.assertEqual(obs.gate.status()['epoch'], epoch_before + 1)
        self.assertEqual(comb.combined_calls, 2)

    def test_keyboard_neutral_vks_excludes_nvda_locks_and_extended_f_keys(self):
        from elite_access.windows_input_observer import _KEYBOARD_NEUTRAL_VKS

        for excluded in (0x0C, 0x13, 0x14, 0x29, 0x2A, 0x2B, 0x2C, 0x2D, 0x5B, 0x5C, 0x5D, 0x90, 0x91, *range(0x7C, 0x88)):
            self.assertNotIn(excluded, _KEYBOARD_NEUTRAL_VKS)
        for required in (0x20, 0x26, 0x28, 0x41, 0xA4):
            self.assertIn(required, _KEYBOARD_NEUTRAL_VKS)

    def test_stuck_vk_persistence_filter_foreground_and_recovery(self):
        class _PressedAPI(FakeAPI):
            def __init__(self):
                super().__init__()
                self.down_vks = frozenset()
                self._tick_gate = threading.Event()
                self._tick_done = threading.Event()
                self._stopped = threading.Event()

            def pressed_keyboard_vks(self):
                return self.down_vks

            def wait_for_messages(self, _timeout_s):
                self._tick_done.set()
                while not self._stopped.is_set():
                    if self._tick_gate.wait(0.05):
                        self._tick_gate.clear()
                        return

            def signal_stop(self):
                self._stopped.set()
                self._tick_gate.set()

        mono = [10.0]
        api = _PressedAPI()
        obs = WindowsInputObserver(
            CONTEXT, self.owner,
            owner_check=lambda _c, _h: True,
            stop=threading.Event(),
            _api_factory=lambda: api,
            _clock_ns=self.clock,
            _mono=lambda: mono[0],
        )
        obs.STUCK_VK_GRACE_SECONDS = 0.05
        obs.start()
        self.addCleanup(lambda: obs.stop(1))
        self.assertTrue(api._tick_done.wait(1.0), 'observer initial park timeout')

        def step():
            api._tick_done.clear()
            api._tick_gate.set()
            self.assertTrue(api._tick_done.wait(1.0), 'observer tick timeout')

        # 1. Brief key hold (< grace) blocks output_ready and arms cleanly on release.
        api.down_vks = frozenset({0x41})
        api.hwnd = 20
        step()
        self.assertFalse(obs.output_ready())
        self.assertFalse(obs.status()['neutral'])
        self.assertEqual(obs.status()['neutral_ignored_vks_count'], 0)
        mono[0] += 0.02
        step()
        self.assertFalse(obs.output_ready())
        api.down_vks = frozenset()
        step()
        self.assertTrue(obs.output_ready())
        self.assertTrue(obs.status()['neutral'])
        self.assertEqual(obs.status()['neutral_ignored_vks_count'], 0)

        # 2. Persistent non-hooked VK (>= grace) promotes to ignored without leaking VK identity.
        api.down_vks = frozenset({0x42})
        api.hwnd = 30
        step()
        self.assertFalse(obs.output_ready())
        mono[0] += 0.06
        step()
        self.assertTrue(obs.output_ready())
        st = obs.status()
        self.assertTrue(st['neutral'])
        self.assertEqual(st['neutral_ignored_vks_count'], 1)
        self.assertNotIn(0x42, st.values())

        # 3. Foreground loss keeps non-modifier stuck VK ignored, so regain arms immediately.
        api.hwnd = 40
        step()
        self.assertTrue(obs.output_ready())
        self.assertEqual(obs.status()['neutral_ignored_vks_count'], 1)

        # 4. Stuck modifier (0xA4) is cleared on foreground loss so Alt+Tab release is required.
        api.down_vks = frozenset({0xA4})
        api.hwnd = 50
        step()
        self.assertFalse(obs.output_ready())
        mono[0] += 0.06
        step()
        self.assertTrue(obs.output_ready())
        self.assertEqual(obs.status()['neutral_ignored_vks_count'], 1)
        api.hwnd = 60
        step()
        self.assertFalse(obs.output_ready())
        self.assertEqual(obs.status()['neutral_ignored_vks_count'], 0)
        api.down_vks = frozenset()
        step()
        self.assertTrue(obs.output_ready())

        # 4b. output_ready() foreground-loss mismatch also clears suppressed modifier VK.
        api.down_vks = frozenset({0xA4})
        api.hwnd = 61
        step()
        self.assertFalse(obs.output_ready())
        mono[0] += 0.06
        step()
        self.assertTrue(obs.output_ready())
        self.assertEqual(obs.status()['neutral_ignored_vks_count'], 1)
        api.hwnd = 999
        self.assertFalse(obs.output_ready())
        self.assertEqual(obs.status()['neutral_ignored_vks_count'], 0)
        api.down_vks = frozenset()
        api.hwnd = 61
        step()
        self.assertTrue(obs.output_ready())

        # 5. Live hook event clears VK from ignored tracking, and unsticking clears too.
        api.down_vks = frozenset({0x43})
        api.hwnd = 70
        step()
        mono[0] += 0.06
        step()
        self.assertEqual(obs.status()['neutral_ignored_vks_count'], 1)
        self.clock.advance()
        api.callback(0, 0x101, 0x43)
        self.assertEqual(obs.status()['neutral_ignored_vks_count'], 0)

        api.down_vks = frozenset({0x44})
        api.hwnd = 80
        step()
        mono[0] += 0.06
        step()
        self.assertEqual(obs.status()['neutral_ignored_vks_count'], 1)
        api.down_vks = frozenset()
        step()
        self.assertEqual(obs.status()['neutral_ignored_vks_count'], 0)

        # 6. stop() clears ignored count back to 0.
        api.down_vks = frozenset({0x45})
        api.hwnd = 90
        step()
        mono[0] += 0.06
        step()
        self.assertEqual(obs.status()['neutral_ignored_vks_count'], 1)
        self.assertTrue(obs.stop(1).complete)
        self.assertEqual(obs.status()['neutral_ignored_vks_count'], 0)

    def test_windows_api_window_pid_treats_invalid_handle_as_zero_and_raises_other_errors(self):
        import ctypes as C
        from ctypes import wintypes as W
        from unittest.mock import Mock
        from elite_access.windows_input_observer import _WindowsAPI

        api = _WindowsAPI.__new__(_WindowsAPI)
        api.C = Mock()
        api.C.byref = C.byref
        api.C.WinError = lambda err: OSError(err, f'winerror_{err}')
        api.W = W
        api.user = Mock()
        api.user.GetWindowThreadProcessId.return_value = 0

        for code in (0, 1400):
            with self.subTest(last_error=code):
                api.C.get_last_error.return_value = code
                self.assertEqual(api.window_pid(1234), 0)

        api.C.get_last_error.return_value = 5
        err = OSError(5, 'access_denied')
        err.winerror = 5
        api.C.WinError = lambda _e: err
        with self.assertRaises(OSError) as ctx:
            api.window_pid(1234)
        self.assertEqual(ctx.exception.winerror, 5)

    def test_sample_treats_zero_pid_and_winerror_1400_as_inactive_and_resamples_foreground(self):
        class _TransientAPI(FakeAPI):
            def __init__(self):
                super().__init__()
                self.pid_error = None
                self.hwnd_seq = []

            def foreground(self):
                self.calls.append(('foreground', threading.get_ident()))
                if self.hwnd_seq:
                    return self.hwnd_seq.pop(0)
                return self.hwnd

            def window_pid(self, hwnd):
                self.calls.append(('pid', hwnd))
                if self.pid_error is not None:
                    raise self.pid_error
                return self.pid

        # 1. WinError 1400 resets _last_sampled_hwnd and marks inactive without fatal error.
        api = _TransientAPI()
        obs = WindowsInputObserver(
            CONTEXT, self.owner,
            owner_check=lambda _c, _h: True,
            stop=threading.Event(),
            _api_factory=lambda: api,
            _clock_ns=self.clock,
        )
        obs._OWNER_CHECK_INTERVAL_S = 60.0
        obs._api = api
        obs._started.set()
        obs.gate.bind()
        obs._sample()
        self.assertTrue(obs.gate.can_observe())
        self.assertEqual(obs._last_sampled_hwnd, 10)

        err_1400 = OSError(1400, 'invalid_window_handle')
        err_1400.winerror = 1400
        api.hwnd = 55
        api.pid_error = err_1400
        obs._sample()
        self.assertIsNone(obs.status()['error'])
        self.assertFalse(obs.gate.can_observe())
        self.assertIsNone(obs._last_sampled_hwnd)
        self.assertEqual(obs._target_hwnd, 0)

        # Next sample recovers cleanly when foreground returns valid game window.
        api.pid_error = None
        api.hwnd = 10
        obs._sample()
        self.assertIsNone(obs.status()['error'])
        self.assertTrue(obs.gate.can_observe())
        self.assertEqual(obs._last_sampled_hwnd, 10)

        # 2. pid == 0 is likewise treated as inactive and resets _last_sampled_hwnd.
        api.hwnd = 66
        api.pid = 0
        obs._sample()
        self.assertIsNone(obs.status()['error'])
        self.assertFalse(obs.gate.can_observe())
        self.assertIsNone(obs._last_sampled_hwnd)
        self.assertEqual(obs._target_hwnd, 0)

        # 3. foreground() is re-sampled after _check_owner_in_sample().
        api.pid = 11
        api.hwnd = 10
        obs._sample()
        self.assertEqual(obs._last_sampled_hwnd, 10)
        api.hwnd_seq = [77, 10]
        obs._sample()
        self.assertEqual(obs._last_sampled_hwnd, 10)
        self.assertTrue(obs.gate.can_observe())

        # 4. Non-1400 OSError still raises (fail-closed).
        err_5 = OSError(5, 'access_denied')
        err_5.winerror = 5
        api.hwnd = 88
        api.pid_error = err_5
        with self.assertRaises(OSError) as ctx:
            obs._sample()
        self.assertEqual(ctx.exception.winerror, 5)

    def test_unhook_winerror_1404_exits_cleanly_while_other_winerror_retries(self):
        class _UnhookErrAPI(FakeAPI):
            def __init__(self, first_winerror):
                super().__init__()
                self.first_winerror = first_winerror
                self.closed = False
                self.unhook_attempts = 0

            def unhook(self, hook):
                self.unhook_attempts += 1
                self.calls.append(('unhook', threading.get_ident()))
                if not self.remove_allowed.is_set():
                    err = OSError(self.first_winerror, 'unhook_err')
                    err.winerror = self.first_winerror
                    raise err

            def close(self):
                self.closed = True

        # ERROR_INVALID_HOOK_HANDLE (1404): treated as already unhooked; _api.close() runs.
        api_1404 = _UnhookErrAPI(1404)
        obs_1404 = WindowsInputObserver(
            CONTEXT, self.owner,
            owner_check=lambda _c, _h: True,
            stop=threading.Event(),
            _api_factory=lambda: api_1404,
            _clock_ns=self.clock,
        )
        obs_1404.start()
        proof = obs_1404.stop(1.0)
        self.assertTrue(proof.complete)
        self.assertTrue(proof.hook_removed)
        self.assertIsNone(proof.error)
        self.assertIsNone(obs_1404._hook)
        self.assertTrue(api_1404.closed)
        self.assertEqual(api_1404.unhook_attempts, 1)

        # Other WinError (e.g. 5): keeps hook/thread alive and retries until allowed.
        api_5 = _UnhookErrAPI(5)
        obs_5 = WindowsInputObserver(
            CONTEXT, self.owner,
            owner_check=lambda _c, _h: True,
            stop=threading.Event(),
            _api_factory=lambda: api_5,
            _clock_ns=self.clock,
        )
        obs_5.start()
        proof_pending = obs_5.stop(0.08)
        self.assertFalse(proof_pending.complete)
        self.assertFalse(proof_pending.hook_removed)
        self.assertTrue(obs_5._thread.is_alive())
        self.assertFalse(api_5.closed)
        api_5.remove_allowed.set()
        self.assertTrue(obs_5.stop(1.0).complete)
        self.assertTrue(api_5.closed)
        self.assertGreaterEqual(api_5.unhook_attempts, 2)
