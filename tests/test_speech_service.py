"""Unit tests for the Prism-backed SpeechService output layer."""
from __future__ import annotations

from types import SimpleNamespace
import threading
import unittest

from elite_access.protocol import SpeechLease, SpeechMessage
from elite_access.speech_service import PrismBackend, SpeechService


class _FakePrismBackendImpl:
    def __init__(self, *, name='NVDA', supports_braille=True):
        self.name = name
        self.features = SimpleNamespace(
            is_supported_at_runtime=True,
            supports_braille=supports_braille,
            supports_stop=True,
        )
        self.spoken: list[tuple[str, bool]] = []
        self.brailled: list[str] = []
        self.stopped = 0
        self.gate = threading.Event()
        self.gate.set()

    def speak(self, text: str, interrupt: bool = False) -> None:
        self.gate.wait(2.0)
        self.spoken.append((text, interrupt))

    def braille(self, text: str) -> None:
        self.brailled.append(text)

    def stop(self) -> None:
        self.stopped += 1


class _FakePrismModule:
    def __init__(self, backend_impl):
        self._impl = backend_impl

    def Context(self):
        impl = self._impl
        return SimpleNamespace(create_best=lambda: impl, create=lambda _bid: impl)


def _msg(text: str, *, priority: int = 50, key: str = 'k', scope: str | None = 'current_menu'):
    lease = None
    if scope is not None:
        lease = SpeechLease('a' * 64, 'sess', 1, scope, 1, '2026-11-27T00:00:00+00:00', '2026-11-27T00:01:00+00:00')
    return SpeechMessage(text, priority, key, live_eligible=True, lease=lease)


class SpeechServiceTests(unittest.TestCase):
    def test_prism_backend_speaks_brailles_and_stops(self):
        impl = _FakePrismBackendImpl(name='NVDA', supports_braille=True)
        backend = PrismBackend(_prism_module=_FakePrismModule(impl))
        self.assertTrue(backend.available())
        self.assertEqual(backend.name, 'prism:NVDA')
        self.assertEqual(backend.speak('Continue', interrupt=True), 0)
        self.assertEqual(backend.braille('Continue'), 0)
        self.assertEqual(backend.stop(), 0)
        self.assertEqual(impl.spoken, [('Continue', True)])
        self.assertEqual(impl.brailled, ['Continue'])
        self.assertEqual(impl.stopped, 1)

    def test_prism_backend_skips_braille_when_unsupported(self):
        impl = _FakePrismBackendImpl(name='OneCore', supports_braille=False)
        backend = PrismBackend(_prism_module=_FakePrismModule(impl))
        self.assertTrue(backend.available())
        self.assertEqual(backend.braille('Test'), 0)
        self.assertEqual(impl.brailled, [])

    def test_service_replaces_pending_focus_and_interrupts(self):
        impl = _FakePrismBackendImpl(name='NVDA')
        impl.gate.clear()
        backend = PrismBackend(_prism_module=_FakePrismModule(impl))
        started = []
        finished = []
        done_evt = threading.Event()

        def on_fin(m, r, ok):
            finished.append((m.text, r['outcome'], ok))
            if len(finished) >= 2:
                done_evt.set()

        svc = SpeechService(
            backend,
            is_current=lambda _m: True,
            on_message_started=lambda m: started.append(m.text),
            on_message_finished=on_fin,
        )
        try:
            svc.enqueue([_msg('First', key='m1')])
            # Give worker a brief moment to pop 'First' and block on gate.
            for _ in range(50):
                if svc.status()['active_key'] == 'm1':
                    break
                threading.Event().wait(0.01)
            svc.enqueue([_msg('Second', key='m2')])
            svc.enqueue([_msg('Third', key='m3')])
            impl.gate.set()
            self.assertTrue(done_evt.wait(2.0))
            self.assertEqual(impl.spoken, [('First', True), ('Third', True)])
            self.assertEqual(started, ['First', 'Third'])
            records = svc.drain_results()
            discarded = [r for r in records if r['kind'] == 'speech_discarded']
            self.assertTrue(any(r['key'] == 'm2' and r['reason'] == 'replaced_by_newer' for r in discarded))
        finally:
            proof = svc.stop(2.0)
            self.assertTrue(proof['complete'])
            self.assertFalse(proof['recovery_required'])

    def test_service_discards_expired_messages_before_send(self):
        impl = _FakePrismBackendImpl(name='NVDA')
        backend = PrismBackend(_prism_module=_FakePrismModule(impl))
        svc = SpeechService(backend, is_current=lambda m: m.key != 'stale')
        try:
            res = svc.enqueue([_msg('Old', key='stale'), _msg('Fresh', key='fresh')])
            self.assertEqual(res['accepted'], 1)
            for _ in range(50):
                if impl.spoken:
                    break
                threading.Event().wait(0.01)
            self.assertEqual(impl.spoken, [('Fresh', True)])
        finally:
            self.assertTrue(svc.stop(2.0)['complete'])

    def test_failed_speak_skips_braille_and_reports_unverified_completion(self):
        class _FailingBackend:
            name = 'fake:failing'
            last_error = None

            def __init__(self):
                self.brailled = []
                self.stopped = 0

            def available(self):
                return True

            def speak(self, text, *, interrupt=False):
                raise RuntimeError('transient nvda rpc error')

            def braille(self, text):
                self.brailled.append(text)
                return 0

            def stop(self):
                self.stopped += 1
                return 0

        backend = _FailingBackend()
        done = threading.Event()
        finished = []

        def on_fin(m, r, ok):
            finished.append((m.key, r['outcome'], ok))
            done.set()

        svc = SpeechService(backend, is_current=lambda _m: True, on_message_finished=on_fin)
        try:
            svc.enqueue([_msg('Options', key='fail-1')])
            self.assertTrue(done.wait(2.0))
            self.assertEqual(finished, [('fail-1', 'failed', False)])
            self.assertEqual(backend.brailled, [])
            self.assertEqual(svc.status()['last_error'], 'RuntimeError')
        finally:
            self.assertTrue(svc.stop(2.0)['complete'])

    def test_refresh_does_not_truncate_completed_focus_when_provider_clears_current_message(self):
        """Regression: UIProvider.message_finished() clears _current_message immediately after
        async Prism/NVDA speak() returns. refresh() must NOT call backend.stop() on already
        finished focus utterances, or NVDA cuts off speech after the first syllable ('Con...').
        """
        impl = _FakePrismBackendImpl(name='NVDA')
        backend = PrismBackend(_prism_module=_FakePrismModule(impl))
        msg = _msg('Continue', key='focus-1', scope='current_menu')
        state = {'current': msg}
        done = threading.Event()

        def on_fin(m, _r, _ok):
            if m is state['current']:
                state['current'] = None
            done.set()

        svc = SpeechService(
            backend,
            is_current=lambda m: m is state['current'],
            on_message_finished=on_fin,
        )
        try:
            svc.enqueue([msg])
            self.assertTrue(done.wait(2.0))
            self.assertEqual(impl.spoken, [('Continue', True)])
            # Provider has already cleared current_message; refresh() must NOT cancel NVDA speech.
            svc.refresh()
            self.assertEqual(impl.stopped, 0)
            records = svc.drain_results()
            self.assertFalse(any(r['kind'] == 'speech_cancelled' for r in records))
        finally:
            self.assertTrue(svc.stop(2.0)['complete'])

    def test_enqueue_does_not_recheck_is_current_redundantly(self):
        impl = _FakePrismBackendImpl(name='NVDA')
        impl.gate.clear()
        backend = PrismBackend(_prism_module=_FakePrismModule(impl))
        checks = []
        svc = SpeechService(backend, is_current=lambda m: (checks.append(m.key), True)[1])
        try:
            svc.enqueue([_msg('Item', key='once')])
            for _ in range(50):
                if svc.status()['active_key'] == 'once':
                    break
                threading.Event().wait(0.01)
            # Validated once in enqueue() and once before send in _run() (not 4x!).
            self.assertEqual(len(checks), 2)
            impl.gate.set()
        finally:
            impl.gate.set()
            self.assertTrue(svc.stop(2.0)['complete'])

    def test_refresh_does_not_cut_off_non_focus_speech_or_pending_alert_when_old_focus_expires(self):
        impl = _FakePrismBackendImpl(name='NVDA')
        backend = PrismBackend(_prism_module=_FakePrismModule(impl))
        valid = {'focus-1': True, 'alert-1': True, 'alert-2': True}
        finished_keys: list[str] = []
        done_first = threading.Event()
        done_second = threading.Event()

        def on_fin(m, _r, _ok):
            finished_keys.append(m.key)
            if m.key == 'focus-1':
                done_first.set()
            elif m.key == 'alert-1':
                done_second.set()

        svc = SpeechService(
            backend,
            is_current=lambda m: valid.get(m.key, False),
            on_message_finished=on_fin,
        )
        try:
            # 1. Speak a focus message, then a low-priority (interrupt=False) non-focus alert.
            svc.enqueue([_msg('Continue', key='focus-1', scope='current_menu')])
            self.assertTrue(done_first.wait(2.0))
            svc.enqueue([_msg('연료 보급 완료', key='alert-1', priority=50, scope='journal_event')])
            self.assertTrue(done_second.wait(2.0))
            self.assertEqual(impl.spoken[-1], ('연료 보급 완료', False))

            # Old focus expires after non-focus alert spoke -> refresh() must NOT stop backend!
            valid['focus-1'] = False
            svc.refresh()
            self.assertEqual(impl.stopped, 0)

            # 2. Speak a new focus message, then queue a pending non-focus alert while worker is blocked.
            valid['focus-2'] = True
            done_focus2 = threading.Event()
            done_alert2 = threading.Event()
            orig_fin = svc.on_message_finished

            def on_fin2(m, r, ok):
                if orig_fin:
                    orig_fin(m, r, ok)
                if m.key == 'focus-2':
                    done_focus2.set()
                elif m.key == 'alert-2':
                    done_alert2.set()

            svc.on_message_finished = on_fin2
            svc.enqueue([_msg('Options', key='focus-2', scope='current_menu')])
            self.assertTrue(done_focus2.wait(2.0))

            # Hold _cond via pending alert before worker pops it: simulate pending non-focus alert.
            with svc._cond:
                svc._sequence += 1
                svc._pending[('message', 'alert-2')] = (
                    svc._sequence,
                    _msg('도킹 요청 완료', key='alert-2', priority=40, scope='journal_event'),
                )
                valid['focus-2'] = False
            # While alert-2 is pending (or active), expired focus-2 must NOT trigger backend.stop().
            svc.refresh()
            self.assertEqual(impl.stopped, 0)
            with svc._cond:
                svc._cond.notify_all()
            self.assertTrue(done_alert2.wait(2.0))
            self.assertEqual(impl.stopped, 0)
        finally:
            self.assertTrue(svc.stop(2.0)['complete'])

    def test_refresh_cancels_inflight_invalid_focus_at_most_once_and_never_silences_new_utterance(self):
        class _RacyBackend:
            name = 'fake:racy'
            last_error = None

            def __init__(self):
                self.spoken = []
                self.stops = 0
                self.speak_entered = threading.Event()
                self.speak_release = threading.Event()
                self.speak_release.set()

            def available(self):
                return True

            def speak(self, text, *, interrupt=False):
                self.speak_entered.set()
                self.speak_release.wait(2.0)
                self.spoken.append((text, interrupt))
                return 0

            def braille(self, text):
                return 0

            def stop(self):
                self.stops += 1
                return 0

        backend = _RacyBackend()
        valid = {'f1': True, 'f2': True}
        f1_done = threading.Event()
        f2_done = threading.Event()

        def on_fin(m, _r, _ok):
            if m.key == 'f1':
                f1_done.set()
            elif m.key == 'f2':
                f2_done.set()

        svc = SpeechService(
            backend,
            is_current=lambda m: valid.get(m.key, False),
            on_message_finished=on_fin,
        )
        # Allow generous lock-wait headroom for this concurrency test's 0.03s sleep on busy CI runners.
        svc._BACKEND_LOCK_TIMEOUT_S = 0.5
        try:
            # Part A: In-flight invalid focus cancelled at most once (no duplicate backend.stop()).
            backend.speak_release.clear()
            svc.enqueue([_msg('First', key='f1', scope='current_menu')])
            self.assertTrue(backend.speak_entered.wait(2.0))
            valid['f1'] = False

            t1 = threading.Thread(target=svc.refresh)
            t2 = threading.Thread(target=svc.refresh)
            t1.start()
            t2.start()
            threading.Event().wait(0.03)
            backend.speak_release.set()
            t1.join(2.0)
            t2.join(2.0)
            self.assertTrue(f1_done.wait(2.0))
            self.assertEqual(backend.stops, 1)
            cancelled = [r for r in svc.drain_results() if r['kind'] == 'speech_cancelled']
            self.assertEqual(len(cancelled), 1)

            # Part B: Race where refresh() sees expired in-flight f1, releases _cond, and a new
            # utterance f2 starts speaking before refresh() acquires _backend_lock -> f2 must NOT
            # be stopped!
            valid['f1'] = True
            f1_done.clear()
            backend.stops = 0
            backend.speak_entered.clear()
            backend.speak_release.clear()
            svc.enqueue([_msg('OldFocus', key='f1', scope='current_menu')])
            self.assertTrue(backend.speak_entered.wait(2.0))

            # f1 is currently holding _backend_lock inside speak(). Expire f1 and launch refresh()
            # so refresh() passes Step 1 under _cond (targeting f1's seq) and blocks on _backend_lock.
            valid['f1'] = False
            refresh_thread = threading.Thread(target=svc.refresh)
            refresh_thread.start()
            threading.Event().wait(0.03)
            # Enqueue f2 and let f1 finish; once f1 finishes, _active_seq is no longer f1's seq,
            # so refresh() must NOT cancel f2 when it acquires _backend_lock.
            svc.enqueue([_msg('BrandNew', key='f2', scope='current_menu')])
            backend.speak_release.set()
            refresh_thread.join(2.0)
            self.assertTrue(f1_done.wait(2.0))
            self.assertTrue(f2_done.wait(2.0))
            self.assertEqual(backend.stops, 0)
            self.assertEqual(backend.spoken[-1], ('BrandNew', True))
        finally:
            backend.speak_release.set()
            self.assertTrue(svc.stop(2.0)['complete'])

    def test_prism_backend_invalidates_on_speak_exception_and_recovers_after_cooldown(self):
        from elite_access.speech_service import SpeechBackendUnavailable

        now = [100.0]
        created: list[object] = []

        class _FlakyBackendImpl(_FakePrismBackendImpl):
            def __init__(self, fail_once=False):
                super().__init__(name='NVDA')
                self.fail_once = fail_once

            def speak(self, text: str, interrupt: bool = False) -> None:
                if self.fail_once:
                    self.fail_once = False
                    raise RuntimeError('nvda restarted')
                super().speak(text, interrupt=interrupt)

        first = _FlakyBackendImpl(fail_once=True)
        second = _FlakyBackendImpl(fail_once=False)
        backends = [first, second]

        class _RotatingPrismModule:
            def Context(self):
                def _create():
                    impl = backends.pop(0)
                    created.append(impl)
                    return impl
                return SimpleNamespace(create_best=_create, create=lambda _bid: _create())

        backend = PrismBackend(_prism_module=_RotatingPrismModule(), _mono=lambda: now[0])
        self.assertTrue(backend.available())
        self.assertEqual(len(created), 1)

        with self.assertRaises(SpeechBackendUnavailable):
            backend.speak('Before restart')
        self.assertIsNone(backend._backend)

        # Within 0.5s cooldown: does not re-create backend or hammer Prism.
        now[0] += 0.2
        self.assertFalse(backend.available())
        with self.assertRaises(SpeechBackendUnavailable):
            backend.speak('During cooldown')
        self.assertEqual(len(created), 1)

        # After cooldown elapses: reconnects cleanly to the new backend instance.
        now[0] += 0.4
        self.assertEqual(backend.speak('After restart', interrupt=True), 0)
        self.assertEqual(len(created), 2)
        self.assertIs(backend._backend, second)
        self.assertEqual(second.spoken, [('After restart', True)])

        # Context creation failure resets _context so the next attempt rebuilds a fresh context.
        ctx_calls: list[int] = []

        class _RebuildPrism:
            def Context(self):
                ctx_calls.append(1)
                if len(ctx_calls) == 1:
                    def _boom():
                        raise RuntimeError('stale ctx')
                    return SimpleNamespace(create_best=_boom, create=lambda _bid: _boom())
                return SimpleNamespace(
                    create_best=lambda: _FakePrismBackendImpl(name='NVDA'),
                    create=lambda _bid: _FakePrismBackendImpl(name='NVDA'),
                )

        b_ctx = PrismBackend(_prism_module=_RebuildPrism(), _mono=lambda: now[0])
        with self.assertRaises(SpeechBackendUnavailable):
            b_ctx.speak('ctx fail')
        self.assertIsNone(b_ctx._context)
        now[0] += 0.6
        self.assertEqual(b_ctx.speak('ctx rebuilt'), 0)
        self.assertEqual(len(ctx_calls), 2)

    def test_stop_does_not_deadlock_when_speak_stalls_on_backend_lock(self):
        import time

        class _StallingBackend:
            name = 'fake:stalling'
            last_error = None

            def __init__(self):
                self.entered = threading.Event()
                self.release = threading.Event()
                self.stops = 0

            def available(self):
                return True

            def speak(self, text, *, interrupt=False):
                self.entered.set()
                self.release.wait(2.0)
                return 0

            def braille(self, text):
                return 0

            def stop(self):
                self.stops += 1
                return 0

        backend = _StallingBackend()
        svc = SpeechService(backend, is_current=lambda _m: True)
        try:
            svc.enqueue([_msg('Stalled', key='stall-1')])
            self.assertTrue(backend.entered.wait(1.0))
            t0 = time.monotonic()
            proof = svc.stop(0.08)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5)
            self.assertFalse(proof['complete'])
            self.assertTrue(proof['worker_alive'])
            self.assertTrue(proof['recovery_required'])
            self.assertEqual(backend.stops, 0)
        finally:
            backend.release.set()
            self.assertTrue(svc.stop(1.0)['complete'])

    def test_interrupt_focus_and_refresh_cancel_state_when_backend_lock_is_busy(self):
        import time

        class _BusyBackend:
            name = 'fake:busy'
            last_error = None

            def __init__(self):
                self.entered = threading.Event()
                self.release = threading.Event()
                self.brailles: list[str] = []
                self.stops = 0

            def available(self):
                return True

            def speak(self, text, *, interrupt=False):
                self.entered.set()
                self.release.wait(2.0)
                return 0

            def braille(self, text):
                self.brailles.append(text)
                return 0

            def stop(self):
                self.stops += 1
                return 0

        # 1. interrupt_focus cancels pending focus, marks _active_cancelled_seq without deadlocking,
        #    and _run() skips braille, delivers the deferred stop, records cancelled outcome with
        #    cleanup_verified=True, and fires on_message_finished before on_focus_interrupted.
        backend = _BusyBackend()
        finished1 = threading.Event()
        interrupted1_evt = threading.Event()
        events1: list[str] = []
        results1: list[tuple[dict, bool]] = []
        interrupted1: list[str] = []

        def _on_fin1(m, r, ok):
            if m.key == 'f-active':
                events1.append('finished')
                results1.append((r, ok))
                finished1.set()

        def _on_int1(m):
            events1.append('interrupted')
            interrupted1.append(m.key)
            interrupted1_evt.set()

        svc = SpeechService(
            backend,
            is_current=lambda _m: True,
            on_message_finished=_on_fin1,
            on_focus_interrupted=_on_int1,
        )
        try:
            svc.enqueue([_msg('ActiveFocus', key='f-active', scope='current_menu')])
            self.assertTrue(backend.entered.wait(1.0))
            active_seq = svc.status() and svc._active_seq
            self.assertIsNotNone(active_seq)
            # Queue a newer focus item while active focus is stalled on _backend_lock.
            svc.enqueue([_msg('PendingFocus', key='f-pending', scope='current_menu')])
            t0 = time.monotonic()
            stopped = svc.interrupt_focus(reason='navigation_keydown')
            elapsed = time.monotonic() - t0
            self.assertFalse(stopped)
            self.assertLess(elapsed, 0.5)
            self.assertEqual(backend.stops, 0)
            with svc._cond:
                self.assertNotIn(('focus', ''), svc._pending)
                self.assertEqual(svc._active_cancelled_seq, active_seq)
            backend.release.set()
            self.assertTrue(finished1.wait(2.0))
            self.assertTrue(interrupted1_evt.wait(2.0))
            self.assertEqual(backend.brailles, [])
            self.assertEqual(backend.stops, 1)
            self.assertEqual(events1, ['finished', 'interrupted'])
            self.assertEqual(interrupted1, ['f-active'])
            self.assertEqual(results1[0][0]['outcome'], 'cancelled')
            self.assertTrue(results1[0][1])
            self.assertIsNone(svc.status()['last_error'])
            with svc._cond:
                self.assertFalse(svc._last_spoken_was_focus)
            cancelled1 = [r for r in svc.drain_results() if r['kind'] == 'speech_cancelled']
            self.assertEqual(len(cancelled1), 1)
            self.assertEqual(cancelled1[0]['reason'], 'navigation_keydown')
        finally:
            backend.release.set()
            self.assertTrue(svc.stop(1.0)['complete'])

        # 2. refresh() clears stale _last_spoken_was_focus from a prior completed focus utterance,
        #    marks _active_cancelled_seq even when _backend_lock is stalled, and _run() delivers the
        #    deferred stop with cancelled outcome and on_message_finished -> on_focus_interrupted order.
        backend2 = _BusyBackend()
        prev_done2 = threading.Event()
        finished2 = threading.Event()
        interrupted2_evt = threading.Event()
        events2: list[str] = []
        results2: list[tuple[dict, bool]] = []
        interrupted2: list[str] = []
        valid = {'r-prev': True, 'r-active': True}

        def _on_fin2(m, r, ok):
            if m.key == 'r-prev':
                prev_done2.set()
            elif m.key == 'r-active':
                events2.append('finished')
                results2.append((r, ok))
                finished2.set()

        def _on_int2(m):
            events2.append('interrupted')
            interrupted2.append(m.key)
            interrupted2_evt.set()

        svc2 = SpeechService(
            backend2,
            is_current=lambda m: valid.get(m.key, False),
            on_message_finished=_on_fin2,
            on_focus_interrupted=_on_int2,
        )
        try:
            # First complete a focus utterance so _last_spoken_was_focus starts True.
            backend2.release.set()
            svc2.enqueue([_msg('PrevFocus', key='r-prev', scope='current_menu')])
            self.assertTrue(prev_done2.wait(2.0))
            with svc2._cond:
                self.assertTrue(svc2._last_spoken_was_focus)
            backend2.brailles.clear()
            backend2.entered.clear()
            backend2.release.clear()

            svc2.enqueue([_msg('ActiveRefresh', key='r-active', scope='current_menu')])
            self.assertTrue(backend2.entered.wait(1.0))
            active_seq2 = svc2._active_seq
            self.assertIsNotNone(active_seq2)
            valid['r-active'] = False
            t0 = time.monotonic()
            status = svc2.refresh()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5)
            self.assertEqual(backend2.stops, 0)
            self.assertEqual(status['active_key'], 'r-active')
            with svc2._cond:
                self.assertEqual(svc2._active_cancelled_seq, active_seq2)
                self.assertFalse(svc2._last_spoken_was_focus)
                self.assertIsNone(svc2._last_spoken_focus_msg)
            backend2.release.set()
            self.assertTrue(finished2.wait(2.0))
            self.assertTrue(interrupted2_evt.wait(2.0))
            self.assertEqual(backend2.brailles, [])
            self.assertEqual(backend2.stops, 1)
            self.assertEqual(events2, ['finished', 'interrupted'])
            self.assertEqual(interrupted2, ['r-active'])
            self.assertEqual(results2[0][0]['outcome'], 'cancelled')
            self.assertTrue(results2[0][1])
            self.assertIsNone(svc2.status()['last_error'])
            with svc2._cond:
                self.assertFalse(svc2._last_spoken_was_focus)
                self.assertIsNone(svc2._last_spoken_focus_msg)
            # Subsequent interrupt_focus must NOT stop again.
            self.assertFalse(svc2.interrupt_focus(reason='navigation_keydown'))
            self.assertEqual(backend2.stops, 1)
            cancelled2 = [r for r in svc2.drain_results() if r['kind'] == 'speech_cancelled']
            self.assertEqual(len(cancelled2), 1)
            self.assertEqual(cancelled2[0]['reason'], 'focus_expired')
        finally:
            backend2.release.set()
            self.assertTrue(svc2.stop(1.0)['complete'])

    def test_interrupt_focus_during_inflight_speak_does_not_rearm_last_spoken_focus(self):
        class _InflightBackend:
            name = 'fake:inflight'
            last_error = None

            def __init__(self):
                self.entered = threading.Event()
                self.release = threading.Event()
                self.stops = 0

            def available(self):
                return True

            def speak(self, text, *, interrupt=False):
                self.entered.set()
                self.release.wait(2.0)
                return 0

            def braille(self, text):
                return 0

            def stop(self):
                self.stops += 1
                return 0

        backend = _InflightBackend()
        finished = threading.Event()
        interrupted_evt = threading.Event()
        events: list[str] = []
        results: list[tuple[dict, bool]] = []
        interrupted: list[str] = []

        def _on_fin(m, r, ok):
            if m.key == 'f-race':
                events.append('finished')
                results.append((r, ok))
                finished.set()

        def _on_int(m):
            events.append('interrupted')
            interrupted.append(m.key)
            interrupted_evt.set()

        svc = SpeechService(
            backend,
            is_current=lambda _m: True,
            on_message_finished=_on_fin,
            on_focus_interrupted=_on_int,
        )
        svc._BACKEND_LOCK_TIMEOUT_S = 0.5
        try:
            svc.enqueue([_msg('Options', key='f-race', scope='current_menu')])
            self.assertTrue(backend.entered.wait(1.0))

            t_int = threading.Thread(target=svc.interrupt_focus, kwargs={'reason': 'navigation_keydown'})
            t_int.start()
            # Wait until interrupt_focus marks the active utterance cancelled under _cond.
            import time
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                with svc._cond:
                    if svc._active_cancelled_seq == svc._active_seq and svc._active_seq is not None:
                        break
                time.sleep(0.002)
            backend.release.set()
            t_int.join(2.0)
            self.assertTrue(finished.wait(2.0))
            self.assertTrue(interrupted_evt.wait(2.0))

            with svc._cond:
                self.assertFalse(svc._last_spoken_was_focus)
                self.assertIsNone(svc._last_spoken_focus_msg)
            self.assertEqual(backend.stops, 1)
            self.assertEqual(interrupted, ['f-race'])
            self.assertEqual(events, ['finished', 'interrupted'])
            self.assertEqual(results[0][0]['outcome'], 'cancelled')
            self.assertTrue(results[0][1])
            self.assertIsNone(svc.status()['last_error'])

            self.assertFalse(svc.interrupt_focus(reason='navigation_keydown'))
            self.assertEqual(backend.stops, 1)
            self.assertEqual(interrupted, ['f-race'])
        finally:
            backend.release.set()
            self.assertTrue(svc.stop(1.0)['complete'])

    def test_interrupt_focus_navigation_keydown_skips_rollback_for_completed_focus(self):
        impl = _FakePrismBackendImpl(name='NVDA')
        backend = PrismBackend(_prism_module=_FakePrismModule(impl))
        done_first = threading.Event()
        done_second = threading.Event()
        interrupted: list[str] = []

        def _on_fin(m, _r, _ok):
            if m.key == 'f-done-1':
                done_first.set()
            elif m.key == 'f-done-2':
                done_second.set()

        svc = SpeechService(
            backend,
            is_current=lambda _m: True,
            on_message_finished=_on_fin,
            on_focus_interrupted=lambda m: interrupted.append(m.key),
        )
        try:
            svc.enqueue([_msg('Napier Hub', key='f-done-1', scope='current_menu')])
            self.assertTrue(done_first.wait(2.0))
            self.assertTrue(svc.interrupt_focus(reason='navigation_keydown'))
            self.assertEqual(impl.stopped, 1)
            self.assertEqual(interrupted, [])
            cancelled = [r for r in svc.drain_results() if r['kind'] == 'speech_cancelled']
            self.assertEqual(len(cancelled), 1)
            self.assertEqual(cancelled[0]['reason'], 'navigation_keydown')

            # Non-navigation interrupts of completed focus still emit on_focus_interrupted.
            svc.enqueue([_msg('Blaha Enterprise', key='f-done-2', scope='current_menu')])
            self.assertTrue(done_second.wait(2.0))
            self.assertTrue(svc.interrupt_focus(reason='non_navigation'))
            self.assertEqual(impl.stopped, 2)
            self.assertEqual(interrupted, ['f-done-2'])
        finally:
            self.assertTrue(svc.stop(1.0)['complete'])


if __name__ == '__main__':
    unittest.main()
