from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from elite_access import i18n, runtime as product, runtime_common as common
from elite_access.assistive_controls import AssistiveController
from elite_access.dashboard import ShipDashboard
from elite_access.official_data import JournalTailer
from elite_access.process_control import OwnedProcessHandle
from elite_access.runtime import game_attach, lifecycle, official_readers, session_bootstrap, worker as runtime_worker
from elite_access.ui import UIProvider
from elite_access.i18n import use_language
from elite_access.product_provider import ProductContext, MenuObservation, ProviderStopProof, UnavailableMenuProvider
from elite_access.menu_acquisition import MenuAcquisition, AcquisitionEvent
from elite_access.protocol import Observation, SpeechMessage
from elite_access.trace import FileLease, TraceBusyError
from input_fakes import FakeObserver


class ProductWorkerTests(unittest.TestCase):
    """No real process, hotkey, desktop, native helper or NVDA is used."""
    def setUp(self):
        self.enterContext(use_language('ko'))
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.exe = self.root / 'game.exe'
        self.exe.write_bytes(b'non-executable fixture')
        self.identity = {'pid': 41, 'creation': 1234, 'path': str(self.exe)}
        self.config = {'project': str(self.root), 'session_id': 'product-fixture', 'mode': 'product'}
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(runtime_worker, 'process_identity', return_value={'pid': 99, 'creation': 1, 'path': 'fixture'}))
        self.desktop = self.stack.enter_context(patch.object(session_bootstrap, 'Desktop'))
        self.stack.enter_context(patch.object(game_attach, 'Desktop', self.desktop))
        self.acquire = self.stack.enter_context(patch.object(OwnedProcessHandle, 'acquire'))
        self.stack.enter_context(patch.object(session_bootstrap, 'processes', return_value=[]))
        self.stack.enter_context(patch.object(game_attach, 'processes', return_value=[]))
        self.stack.enter_context(patch.object(session_bootstrap, 'journal_directory', return_value=self.root / 'journals'))
        self.transport_class = self.stack.enter_context(patch.object(lifecycle, 'PrismBackend'))
        self.transport_class.return_value.available.return_value = False
        self.transport_class.return_value.name = 'prism:unavailable'
        self.hotkeys_class = self.stack.enter_context(patch.object(lifecycle, 'StopHotkey'))
        self.hotkeys_class.return_value.thread.is_alive.return_value = False
        self.hotkeys_class.return_value.warning = None
        self.engine_class = self.stack.enter_context(patch.object(session_bootstrap, 'AccessibilityEngine'))
        self.controller_class = self.stack.enter_context(patch.object(session_bootstrap, 'AssistiveController'))
        self.controller_class.return_value.consume.return_value = []
        self.controller_class.return_value.consume_official.return_value = []
        self.controller_class.return_value.message_is_current.return_value = True
        self.worker = product.ProductWorker(self.config, provider_factory=UnavailableMenuProvider,
                                            acquisition_factory=lambda _: MenuAcquisition(),
                                            input_observer_factory=FakeObserver)
        self.worker.session.mkdir(parents=True)
        self.worker.install = {'build_id': hashlib.sha256(self.exe.read_bytes()).hexdigest(),
                               'executable': str(self.exe), 'install_root': str(self.root),
                               'launcher': 'fixture-launcher', 'present_additions': []}
        self.worker.signature = common.executable_signature(self.exe)
        self.handle = Mock()
        self.handle.probe.return_value = {'identity': self.identity, 'status': 'running', 'running': True,
                                         'handle_verified': True, 'signaled': False, 'exit_code': None}
        self.handle.matches.return_value = True
        self.handle._check_running_input_owner.side_effect = lambda identity: self.handle.matches(identity)
        self.worker.owned_handle = self.handle
        self.worker.state.update(game=self.identity, game_owned=True, owned_game_handle_retained=True,
                                 phase=product.PRODUCT_STOPPED, build_id=self.worker.install['build_id'])
        self.records = []
        def append(source, kind, payload, observed_at=None):
            value = Observation(self.worker.install['build_id'], self.config['session_id'],
                len(self.records) + 1, observed_at or common.now(), source, kind, payload).to_dict()
            self.records.append(value)
            return value
        self.worker.store = Mock(append=Mock(side_effect=append))

    def command(self, kind, **extra):
        return {'id': 'a' * 32, 'mode': 'product', 'session_id': self.config['session_id'],
                'generation': self.worker.state['generation'], 'created_at': common.now(), 'kind': kind, **extra}

    def queue(self, command, name=None):
        path = self.worker.session / 'commands' / ((name or command['id']) + '.json')
        common.atomic_json(path, command)
        return self.worker.session / 'receipts' / path.name

    def attach_mock_speech(self):
        speech = Mock()
        speech.enqueue.return_value = {'accepted': 1, 'pending': 1, 'accepting': True}
        speech.refresh.return_value = {'complete': False, 'recovery_required': False}
        speech.stop.return_value = {'complete': True, 'recovery_required': False}
        speech.drain_results.return_value = []
        self.worker.speech = speech
        self.worker.transport = Mock(speak=Mock(return_value=0), braille=Mock(return_value=0))
        return speech

    def real_speech_transport(self, *, block_speak=False):
        class _FakePrismTransport:
            def __init__(self):
                self.name = 'prism:NVDA'
                self.last_error = None
                self.spoken = []
                self.brailled = []
                self.stopped = 0
                self.gate = threading.Event()
                self.entered = threading.Event()
                if not block_speak:
                    self.gate.set()
                self.speak = Mock(side_effect=self._speak)
                self.braille = Mock(side_effect=self._braille)

            def available(self):
                return True

            def _speak(self, text, *, interrupt=False):
                self.entered.set()
                self.gate.wait(2.0)
                self.spoken.append((text, interrupt))
                return 0

            def _braille(self, text):
                self.brailled.append(text)
                return 0

            def stop(self):
                self.stopped += 1
                self.gate.set()
                return 0

            def release_all(self):
                self.gate.set()

        transport = _FakePrismTransport()
        self.transport_class.return_value = transport
        return transport

    def retain_speech_cleanup(self, speech, transport):
        def cleanup():
            transport.release_all()
            speech.stop(1)
            self.assertFalse(speech.status()['worker_alive'], speech.status())
        self.addCleanup(cleanup)

    def wait_for(self, predicate):
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if predicate():
                return
            threading.Event().wait(.002)
        self.assertTrue(predicate())

    def test_start_pause_resume_retains_same_capability_and_uses_fresh_epoch(self):
        self.assertTrue(self.worker.start_cycle())
        old_context, old_engine, old_provider = self.worker.context, self.worker.engine, self.worker.provider
        first_readers = self.worker.readers
        self.assertFalse(self.worker.state['menus']['ready'])
        self.assertFalse(self.worker.state['menus']['product_eligible'])
        self.assertTrue(self.worker.pause())
        self.assertEqual(self.worker.state['phase'], product.PRODUCT_STOPPED)
        self.assertIs(self.worker.owned_handle, self.handle)
        self.handle.close.assert_not_called()
        self.desktop.assert_not_called()
        old_engine.end_session.assert_called_once()
        self.assertIsNone(self.worker.controller)
        self.assertEqual(self.worker.readers, [])
        stops = [row['payload'] for row in self.records if row['kind'] == 'product_cycle_stopped']
        self.assertEqual(stops, [{'generation': old_context.generation, 'reason': 'requested'}])
        self.assertTrue(self.worker.start_cycle())
        self.assertEqual(self.worker.context.generation, old_context.generation + 1)
        self.assertIsNot(self.worker.provider, old_provider)
        self.assertIsNot(self.worker.readers[0][1], first_readers[0][1])
        self.assertEqual(self.engine_class.call_count, 2)
        self.acquire.assert_not_called()
        self.handle.matches.assert_called_with(self.identity)

    def test_stop_record_failure_leaves_cleanup_recoverable(self):
        self.assertTrue(self.worker.start_cycle())
        self.worker.store.append.side_effect = OSError('trace write failed')
        self.assertTrue(self.worker.pause())
        self.assertTrue(self.worker.state['trace_degraded'])
        self.assertEqual(self.worker.state['trace_error'], 'OSError')
        self.assertEqual(self.worker.state['cleanup_state'], 'complete')
        self.assertIsNone(self.worker.engine)
        self.assertIs(self.worker.owned_handle, self.handle)

    def test_resume_refuses_reused_pid_or_closed_capability(self):
        self.handle.matches.return_value = False
        with self.assertRaisesRegex(RuntimeError, '신원'):
            self.worker.start_cycle()
        self.acquire.assert_not_called()
        self.worker.owned_handle = None
        with self.assertRaisesRegex(RuntimeError, '재취득'):
            self.worker.start_cycle()
        self.acquire.assert_not_called()

    def test_resume_refuses_changed_build(self):
        self.exe.write_bytes(b'different fixture')
        with self.assertRaises(RuntimeError):
            self.worker.start_cycle()
        self.engine_class.assert_not_called()

    def test_exit_between_wait_and_identity_uses_only_retained_handle_exit_proof(self):
        self.handle.matches.return_value = False
        exited = {**self.handle.probe.return_value, 'status': 'exited', 'running': False,
                  'signaled': True, 'exit_code': 0}
        self.handle.wait_exit.return_value = exited
        self.assertEqual(self.worker.retained_game(), exited)
        self.handle.wait_exit.assert_called_once_with(.1)
        self.assertFalse(self.worker.state['game_still_running'])
        self.assertIsNone(self.worker.state['last_error'])
        self.acquire.assert_not_called()

    def test_failed_identity_query_never_turns_timeout_or_unknown_into_exit(self):
        self.handle.matches.return_value = False
        for value in ({**self.handle.probe.return_value, 'error': 'process_exit_timeout'},
                      {**self.handle.probe.return_value, 'status': 'unknown', 'running': None},
                      {**self.handle.probe.return_value, 'status': 'exited', 'running': False,
                       'signaled': True, 'exit_code': 0,
                       'identity': {**self.identity, 'creation': 9999}}):
            with self.subTest(result=value):
                self.handle.wait_exit.return_value = value
                with self.assertRaisesRegex(RuntimeError, '신원'):
                    self.worker.retained_game()
                self.assertNotIn('game_exit', self.worker.state)
        self.acquire.assert_not_called()

    def test_different_retained_identity_is_rejected_without_waiting_for_exit(self):
        self.handle.probe.return_value = {**self.handle.probe.return_value,
            'identity': {**self.identity, 'creation': 9999}}
        with self.assertRaisesRegex(RuntimeError, '신원'):
            self.worker.retained_game()
        self.handle.wait_exit.assert_not_called()
        self.acquire.assert_not_called()

    def test_exit_before_poll_is_cleaned_without_runtime_failure(self):
        self.worker.start_cycle()
        self.handle.probe.return_value = {**self.handle.probe.return_value,
            'status': 'exited', 'running': False, 'signaled': True, 'exit_code': 0}
        self.worker.poll()
        self.assertFalse(self.worker.state['product_running'])
        self.assertEqual(self.worker.state['stop_reason'], 'game_exited')
        self.assertIsNone(self.worker.state['last_error'])
        self.assertTrue(self.worker.state['instrumentation_restored'])

    def test_exit_during_provider_poll_discards_pending_observation_without_identity_error(self):
        self.worker.start_cycle()
        observation = MenuObservation(self.worker.context, 'semantic', {}, common.now())
        def exiting():
            self.handle.probe.return_value = {**self.handle.probe.return_value,
                'status': 'exited', 'running': False, 'signaled': True, 'exit_code': 0}
            return [observation]
        self.worker.provider.poll = Mock(side_effect=exiting)
        self.worker.readers = []
        self.worker.poll()
        self.controller_class.return_value.consume.assert_not_called()
        self.assertEqual(self.worker.state['stop_reason'], 'game_exited')
        self.assertIsNone(self.worker.state['last_error'])

    def test_stop_during_cycle_build_check_survives_initial_and_resume(self):
        for generation in (0, 2):
            with self.subTest(generation=generation):
                self.worker.state['generation'] = generation
                self.worker.stop.clear()
                self.worker.provider_factory = Mock()
                with patch.object(common, 'verify_executable', side_effect=lambda *args: self.worker.stop.set()):
                    self.assertFalse(self.worker.start_cycle())
                self.assertTrue(self.worker.stop.is_set())
                self.assertEqual(self.worker.state['phase'], product.PRODUCT_STOPPED)
                self.worker.provider_factory.assert_not_called()

    def test_bootstrap_hotkeys_are_cleaned_without_game_or_provider(self):
        self.worker.owned_handle = None
        published = []
        publish = self.worker.publish
        def checked_publish(phase=None, **kwargs):
            publish(phase, **kwargs)
            published.append((self.worker.state['phase'], self.worker.hotkeys is not None))
        def boot():
            self.worker.prepare_output()
            self.worker.stop.set()
        with patch.object(self.worker, 'bootstrap', side_effect=boot), \
                patch.object(self.worker, 'publish', side_effect=checked_publish):
            self.worker.run()
        self.hotkeys_class.return_value.__exit__.assert_called_once()
        self.assertIsNone(self.worker.hotkeys)
        self.assertIsNone(self.worker.transport)
        self.assertEqual(self.worker.state['phase'], 'closed')
        self.assertFalse(any(phase == 'closed' and hotkey for phase, hotkey in published), published)

    def test_nonobject_stop_marker_does_not_kill_watcher(self):
        self.worker.watcher_done = Mock()
        self.worker.watcher_done.wait.side_effect = [False, False, True]
        with patch.object(Path, 'read_text', side_effect=['[]', json.dumps(self.command('stop'))]):
            self.worker.watch_stop()
        self.assertTrue(self.worker.stop.is_set())

    def test_game_exit_never_publishes_closed_before_hotkey_cleanup(self):
        published = []
        publish = self.worker.publish
        def observe_publish(phase=None, **kwargs):
            publish(phase, **kwargs)
            published.append((self.worker.state['phase'], self.worker.hotkeys is not None))
        def begin_then_exit():
            self.worker.prepare_output()
            self.handle.probe.return_value = {'identity': self.identity, 'status': 'exited',
                'running': False, 'handle_verified': True, 'signaled': True, 'exit_code': 0}
        self.hotkeys_class.return_value.thread.is_alive.side_effect = [True, True, False]
        with patch.object(self.worker, 'bootstrap', side_effect=begin_then_exit), \
             patch.object(self.worker, 'process_commands', side_effect=lambda: self.worker.pause()), \
             patch.object(self.worker, 'publish', side_effect=observe_publish):
            self.worker.run()
        self.assertTrue(any(phase == product.PRODUCT_RECOVERY for phase, _ in published), published)
        self.assertFalse(any(phase == 'closed' and hotkey for phase, hotkey in published), published)
        self.assertEqual(self.worker.state['phase'], 'closed')
        self.handle.close.assert_called_once()

    def test_restore_failure_retains_owner_and_cannot_resume(self):
        self.worker.start_cycle()
        self.worker.provider = Mock()
        self.worker.provider.stop.return_value = ProviderStopProof(instrumentation_used=True,
                                                                  detail='supervised_recovery_pending')
        self.assertFalse(self.worker.pause())
        self.assertEqual(self.worker.state['phase'], product.PRODUCT_RECOVERY)
        self.assertFalse(self.worker.state['instrumentation_restored'])
        self.assertTrue(self.worker.state['owned_game_handle_retained'])
        with self.assertRaisesRegex(RuntimeError, '복원'):
            self.worker.start_cycle()
        self.handle.close.assert_not_called()
        self.handle.request_termination.assert_not_called()
        self.desktop.assert_not_called()

    def test_provider_exception_or_arbitrary_dict_cannot_prove_cleanup(self):
        for proof in ({'restoration_verified': True}, None):
            self.worker.provider = Mock(stop=Mock(return_value=proof))
            self.assertFalse(self.worker.pause())
        self.worker.provider = Mock(stop=Mock(side_effect=OSError('fixture error')))
        self.assertFalse(self.worker.pause())
        self.assertEqual(self.worker.state['phase'], product.PRODUCT_RECOVERY)

    def test_stuck_hotkey_thread_is_retained_for_retry(self):
        self.worker.start_cycle()
        self.worker.hotkeys.thread.is_alive.return_value = True
        self.assertFalse(self.worker.pause())
        self.assertIsNotNone(self.worker.hotkeys)
        self.worker.hotkeys.thread.is_alive.return_value = False
        self.assertTrue(self.worker.pause())
        self.assertIsNone(self.worker.hotkeys)

    def test_delivery_enqueues_valid_messages_without_direct_main_thread_transport(self):
        self.worker.start_cycle()
        speech = self.attach_mock_speech()
        message = SpeechMessage('current', 1, 'fixture')
        self.worker.deliver([message])
        speech.enqueue.assert_called_once_with([message])
        self.worker.transport.speak.assert_not_called()
        self.worker.transport.braille.assert_not_called()

    def test_stopped_or_expired_message_never_calls_transport(self):
        self.worker.start_cycle()
        speech = self.attach_mock_speech()
        self.worker.controller.message_is_current.return_value = False
        self.worker.deliver([Mock(priority=1, key='old')])
        self.worker.transport.speak.assert_not_called()
        self.worker.controller.message_is_current.return_value = True
        self.worker.stop.set()
        self.worker.deliver([Mock(priority=1, key='stopped')])
        self.worker.transport.speak.assert_not_called()
        self.worker.transport.braille.assert_not_called()
        self.assertEqual([call.args[0] for call in speech.enqueue.call_args_list], [[], []])

    def test_game_exit_prevents_enqueue_and_transport_delivery(self):
        self.worker.start_cycle()
        speech = self.attach_mock_speech()
        self.handle.probe.return_value = {'identity': self.identity, 'status': 'exited', 'running': False,
                                         'handle_verified': True, 'signaled': True, 'exit_code': 0}
        self.worker.deliver([SpeechMessage('current', 1, 'fixture')])
        speech.enqueue.assert_called_once_with([])
        self.worker.transport.speak.assert_not_called()
        self.worker.transport.braille.assert_not_called()

    def test_stop_during_reader_prevents_provider_poll(self):
        self.worker.start_cycle()
        self.worker.provider = Mock()
        def stop_during_poll():
            self.worker.stop.set()
            return []
        reader = Mock(poll_samples=Mock(side_effect=stop_during_poll), drain_diagnostics=Mock(return_value=[]))
        self.worker.readers = [('journal', reader)]
        self.worker.poll()
        self.worker.provider.poll.assert_not_called()

    def test_native_batch_discards_passed_focus_and_repeat_uses_last_focus(self):
        from elite_access.accessibility import AccessibilityEngine, NativeSourceContract
        from elite_access.assistive_controls import AssistiveController
        from elite_access.protocol import Observation
        transport = self.real_speech_transport()
        self.worker.start_cycle()
        speech = self.worker.speech
        self.retain_speech_cleanup(speech, transport)
        build, session = self.worker.context.build_id, self.worker.context.session_id
        contract = NativeSourceContract(build, 'fixture-producer', 'a' * 64, 'b' * 64, frozenset({'fixture'}))
        fixture_now = datetime.now(timezone.utc)
        self.worker.engine = AccessibilityEngine(expected_build_id=build, expected_session_id=session,
                                                trusted_native_sources=[contract], now=lambda: fixture_now)
        self.worker.controller = AssistiveController(self.worker.engine, mode='product')
        sequence = 0
        def append(source, kind, payload, observed_at=None):
            nonlocal sequence
            sequence += 1
            return Observation(build, session, sequence, observed_at or common.now(), source, kind, payload)
        self.worker.store.append.side_effect = append
        # Drain the host's initial unavailable-acquisition gap before creating
        # this separately enrolled fixture producer's fresh observations.
        self.worker.poll_acquisition()
        fixture_now += timedelta(milliseconds=1)
        observed = fixture_now.isoformat()
        def menu(label, focused=True):
            state = dict(screen_id='fixture-menu', control_id=label, role='button', label=label,
                         focused=focused, visible=True, enabled=True, generation=1,
                         source='native', observed_at=observed)
            proof = dict(producer_id=contract.producer_id, producer_sha256='a' * 64,
                         binding_contract_sha256='b' * 64, binding_id='fixture', build_id=build,
                         session_id=session, source_kind='runtime-binding', control_id=label,
                         control_owner='control', label_owner='label', generation=1,
                         label_sha256=hashlib.sha256(label.encode()).hexdigest())
            return MenuObservation(self.worker.context, 'semantic_state', {'state': state, 'provenance': proof}, observed)
        self.worker.provider = Mock(poll=Mock(return_value=[menu('First'), menu('Second'), menu('Last')]))
        self.worker.hotkey_commands.put('repeat')
        self.worker.poll()
        prepared = [call.args[2]['text'] for call in self.worker.store.append.call_args_list
                    if call.args[1] == 'speech_prepared']
        self.assertEqual(sum('Last' in text for text in prepared), 2, prepared)
        self.assertFalse(any('First' in text or 'Second' in text for text in prepared), prepared)
        self.wait_for(lambda: any('Last' in text for text, _ in transport.spoken))
        previous_count = len(prepared)
        self.worker.provider.poll.return_value = [menu('Passing'), menu('Unknown', focused=None)]
        self.worker.poll()
        self.assertEqual(sum(call.args[1] == 'speech_prepared'
                             for call in self.worker.store.append.call_args_list), previous_count)
        self.assertIsNone(self.worker.engine.semantic_state)

    def test_acquisition_host_checkpoint_reuses_only_original_live_capability(self):
        self.worker.start_cycle()
        context = self.worker.context
        proof = self.worker.acquisition_host_check(context, self.handle)
        self.assertEqual(proof.context, context)
        self.assertTrue(proof.running)
        self.acquire.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, 'context_changed'):
            self.worker.acquisition_host_check(replace(context), self.handle)
        with self.assertRaisesRegex(RuntimeError, 'context_changed'):
            self.worker.acquisition_host_check(context, Mock())
        self.handle.probe.return_value = {**self.handle.probe.return_value,
            'identity': {**self.identity, 'creation': 999}}
        with self.assertRaisesRegex(RuntimeError, 'game_unverified'):
            self.worker.acquisition_host_check(context, self.handle)
        self.handle.close.assert_not_called()

    def test_acquisition_diagnostics_never_fill_semantics_and_gap_invalidates(self):
        self.worker.start_cycle()
        self.worker.poll_acquisition()
        engine = self.worker.engine
        engine.invalidate_menu_observation_gap.reset_mock()
        events = [AcquisitionEvent(self.worker.context, self.worker.acquisition_run_id,
                    self.worker.acquisition_revision + i, 'fixture-capture', kind, common.now(),
                    reason='fixture_' + kind, diagnostics={'label': 'untrusted research label'})
                  for i, kind in enumerate(('captured', 'invalidated'), 1)]
        acquisition = Mock()
        acquisition.poll.return_value = events
        acquisition.status.return_value = {'ready': False, 'local_fields_ready': [], 'state': 'invalidated'}
        self.worker.acquisition = acquisition
        self.worker.poll_acquisition()
        self.worker.controller.consume.assert_not_called()
        engine.invalidate_menu_observation_gap.assert_called_once_with('fixture_invalidated')
        self.assertEqual(self.worker.state['menu_acquisition']['state'], 'invalidated')
        self.assertTrue(all(r['source'] == 'system' for r in self.records
                            if r['kind'] == 'menu_acquisition_diagnostic'))
        with self.assertRaisesRegex(RuntimeError, 'context_or_order_invalid'):
            self.worker.poll_acquisition()  # The same revisions cannot replay.

    def test_acquisition_cleanup_pending_keeps_host_and_prevents_resume(self):
        self.worker.start_cycle()
        acquisition = Mock()
        acquisition.status.return_value = {'ready': False, 'state': 'stopping'}
        acquisition.stop.side_effect = [ProviderStopProof(pending_jobs=1, detail='fixture_busy'),
            ProviderStopProof(no_attach_verified=True, recovery_required=False)]
        self.worker.acquisition = acquisition
        self.assertFalse(self.worker.pause())
        self.assertEqual(self.worker.state['phase'], product.PRODUCT_RECOVERY)
        self.assertIs(self.worker.acquisition, acquisition)
        self.assertIs(self.worker.owned_handle, self.handle)
        self.handle.close.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, '복원'):
            self.worker.start_cycle()
        self.assertTrue(self.worker.pause(reason='recovery_retry'))
        self.assertIsNone(self.worker.acquisition)
        self.handle.close.assert_not_called()
        self.desktop.assert_not_called()

    def test_read_only_acquisition_cannot_claim_cleanup_by_instrumentation_restoration(self):
        self.worker.start_cycle()
        self.worker.acquisition = Mock()
        self.worker.acquisition.status.return_value = {'ready': False}
        self.worker.acquisition.stop.return_value = ProviderStopProof(
            instrumentation_used=True, restoration_verified=True, recovery_required=False)
        self.assertFalse(self.worker.pause())
        self.assertEqual(self.worker.state['menu_acquisition_cleanup']['detail'], 'invalid_acquisition_stop_proof')
        self.handle.close.assert_not_called()

    def test_normal_acquisition_stop_pending_is_not_reported_as_a_new_failure(self):
        self.worker.start_cycle()
        acquisition = Mock()
        acquisition.status.return_value = {'ready': False, 'worker_alive': True, 'reason': 'stop_requested',
                                           'cleanup': {'detail': 'worker_still_running'}}
        acquisition.stop.side_effect = [ProviderStopProof(pending_jobs=1, detail='worker_still_running'),
            ProviderStopProof(no_attach_verified=True, recovery_required=False)]
        self.worker.acquisition = acquisition
        transport = self.worker.transport = Mock()
        self.assertFalse(self.worker.pause())
        self.assertTrue(self.worker.state['cleanup_pending'])
        self.assertEqual(self.worker.state['cleanup_state'], 'pending')
        self.assertIs(self.worker.transport, transport)
        self.assertIsNone(self.worker.state['last_error'])
        self.assertIs(self.worker.owned_handle, self.handle)
        self.assertTrue(self.worker.pause(reason='recovery_retry'))
        self.assertFalse(self.worker.state['cleanup_pending'])
        self.assertEqual(self.worker.state['cleanup_state'], 'complete')
        self.assertIsNone(self.worker.state['last_error'])
        self.assertIsNone(self.worker.transport)
        self.assertEqual(transport.speak.call_count, 2)

    def test_cleanup_error_after_stop_proof_is_not_hidden_by_normal_stop_reason(self):
        self.worker.start_cycle()
        self.worker.acquisition = Mock()
        self.worker.acquisition.stop.return_value = ProviderStopProof(pending_jobs=1, detail='worker_still_running')
        self.worker.acquisition.status.return_value = {'worker_alive': True, 'reason': 'stop_requested',
                                                      'cleanup': {'detail': 'fixture_close_failed'}}
        self.assertFalse(self.worker.pause())
        self.assertFalse(self.worker.state['cleanup_pending'])
        self.assertEqual(self.worker.state['cleanup_state'], 'failed')
        self.assertEqual(self.worker.state['last_error'], 'product_cleanup_unverified')

    def test_stop_receipt_separates_accepted_pending_from_failed_cleanup(self):
        for pending in (True, False):
            self.worker.state['phase'] = product.PRODUCT_ACTIVE
            receipt_path = self.queue(self.command('stop', id=('b' if pending else 'c')*32))
            def stop():
                self.worker.stop.set()
                self.worker.state['cleanup_pending'] = pending
                return False
            with patch.object(self.worker, 'pause', side_effect=stop):
                self.worker.process_commands()
            receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
            self.assertIs(receipt['success'], pending)
            self.assertTrue(receipt['stop_requested'])
            self.assertFalse(receipt['cleanup_complete'])
            self.assertIs(receipt['cleanup_pending'], pending)
            self.handle.close.assert_not_called()
            self.desktop.assert_not_called()

    def test_cleanup_failure_preserves_original_runtime_error(self):
        self.worker.start_cycle()
        self.worker.state['last_error'] = 'fixture_original_runtime_error'
        self.worker.acquisition = Mock()
        self.worker.acquisition.status.return_value = {'ready': False, 'worker_alive': True, 'reason': 'cleanup_failure'}
        self.worker.acquisition.stop.return_value = ProviderStopProof(pending_jobs=1, detail='fixture_cleanup_failure')
        self.assertFalse(self.worker.pause())
        self.assertEqual(self.worker.state['last_error'], 'fixture_original_runtime_error')
        self.assertFalse(self.worker.state['cleanup_pending'])

    def test_recovery_retains_handle_after_receipt_error_and_hotkey_only_failure(self):
        self.worker.cleanup_proof = UnavailableMenuProvider().stop()
        self.worker.hotkeys = Mock()
        attempts = []
        def retry():
            self.handle.close.assert_not_called()
            attempts.append(1)
            if len(attempts) == 1:
                raise OSError('fixture receipt write failure')
            self.worker.hotkeys = None
        with patch.object(self.worker, 'process_commands', side_effect=retry), patch.object(time, 'sleep'):
            self.worker.maintain_recovery()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.worker.state['recovery_control_error'], 'OSError')
        self.handle.close.assert_not_called()

    def test_official_source_timestamp_is_not_receipt_timestamp(self):
        from test_official_ingress import make_sample
        self.worker.start_cycle()
        payload = {'event': 'Status', 'timestamp': '2020-01-01T00:00:00Z'}
        sample = make_sample(payload)
        reader = Mock(poll_samples=Mock(return_value=[sample]), reader_run_id=sample.origin.reader_run_id,
                      drain_diagnostics=Mock(return_value=[]))
        self.worker.readers = [('status', reader)]
        self.worker.poll()
        event = next(row for row in self.records if row['source'] == 'status')
        self.assertNotEqual(event['observed_at'], payload['timestamp'])
        self.assertEqual(event['payload']['timestamp'], payload['timestamp'])
        receipt = next(row for row in self.records if row['kind'] == 'official_source_receipt')
        self.assertEqual(receipt['payload']['observation_seq'], event['seq'])
        self.assertEqual(receipt['payload']['origin']['read_completed_at'], sample.origin.read_completed_at)
        self.worker.controller.consume_official.assert_called_once_with(event, sample)

    def test_real_official_readers_preserve_receipts_through_product_poll(self):
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.assistive_controls import AssistiveController
        self.worker.start_cycle()
        original_readers = dict(self.worker.readers)
        for source, reader in original_readers.items():
            self.worker.engine.bind_official_reader.assert_any_call(source, reader.reader_run_id)
        self.worker.engine = AccessibilityEngine(expected_build_id=self.worker.install['build_id'],
            expected_session_id=self.config['session_id'])
        self.worker.controller = AssistiveController(self.worker.engine, mode='product')
        for source, reader in self.worker.readers:
            self.worker.engine.bind_official_reader(source, reader.reader_run_id)
        directory = self.root / 'journals'
        directory.mkdir()
        payload = {'event': 'Status', 'timestamp': common.now(), 'Flags': 1 << 24,
                   'Fuel': {'FuelMain': 3}}
        (directory / 'Status.json').write_text(json.dumps(payload), encoding='utf-8')
        journal = {'event': 'Location', 'timestamp': (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
                   'StarSystem': 'Fixture system'}
        (directory / 'Journal.fixture.log').write_text(json.dumps(journal) + '\n', encoding='utf-8')
        self.worker.poll()
        self.assertIsNone(self.worker.engine.last_rejection)
        for source, state_id in [('status', 'fuel.main'), ('journal', 'location.system')]:
            event = next(row for row in self.records if row['source'] == source)
            receipt = next(row for row in self.records if row['kind'] == 'official_source_receipt'
                           and row['payload']['observation_seq'] == event['seq'])
            evidence = self.worker.engine.read_state(state_id).evidence[0]
            self.assertEqual(evidence.origin.to_dict(), receipt['payload']['origin'])
            self.assertEqual(evidence.received_timestamp, evidence.origin.read_completed_at)
            self.assertEqual(evidence.ingress_timestamp, event['observed_at'])
            self.assertFalse(evidence.origin.writer_process_verified)
        self.worker.poll()
        self.assertEqual(sum(row['kind'] == 'official_source_receipt' for row in self.records), 2)

        # File replacement precedes the new row; corruption after a row follows
        # it. Preserve both orders rather than invalidating every batch last.
        journal_path = directory / 'Journal.fixture.log'
        replacement = directory / 'replacement.tmp'
        journal.update(timestamp=common.now(), StarSystem='Replacement')
        replacement.write_text(json.dumps(journal) + '\n', encoding='utf-8')
        replacement.replace(journal_path)
        self.worker.poll()
        row = self.worker.engine.read_state('location.system')
        self.assertEqual((row.value, row.status), ('Replacement', 'current'))
        journal.update(timestamp=common.now(), StarSystem='Before corruption')
        with journal_path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(journal) + '\nnot-json\n')
        self.worker.poll()
        row = self.worker.engine.read_state('location.system')
        self.assertEqual((row.value, row.status), ('Before corruption', 'last_known'))
        journal.update(timestamp=common.now(), StarSystem='After corruption')
        with journal_path.open('a', encoding='utf-8') as stream:
            stream.write('not-json\n' + json.dumps(journal) + '\n')
        self.worker.poll()
        row = self.worker.engine.read_state('location.system')
        self.assertEqual((row.value, row.status), ('After corruption', 'current'))

    def test_pause_stops_speech_service_and_retains_game_handle(self):
        transport = self.real_speech_transport()
        self.worker.start_cycle()
        speech = self.worker.speech
        self.retain_speech_cleanup(speech, transport)
        self.worker.deliver([SpeechMessage('pending', 50, 'pending')])
        self.wait_for(lambda: any(t == 'pending' for t, _ in transport.spoken))
        self.assertTrue(self.worker.pause(speech_timeout=1))
        self.assertTrue(speech.status()['complete'])
        self.assertIsNone(self.worker.speech)
        self.assertIsNone(self.worker.transport)
        self.assertIs(self.worker.owned_handle, self.handle)
        self.assertEqual(self.worker.state['phase'], product.PRODUCT_STOPPED)
        self.assertTrue(self.worker.state['output_cleanup_verified'])
        self.handle.close.assert_not_called()

    def test_pause_queue_exception_retains_resources_and_suppresses_direct_notice(self):
        self.worker.start_cycle()
        speech = self.attach_mock_speech()
        transport = self.worker.transport
        speech.stop.side_effect = OSError('invented stop failure')
        self.assertFalse(self.worker.pause(speech_timeout=.01))
        self.assertIs(self.worker.speech, speech)
        self.assertIs(self.worker.transport, transport)
        self.assertIs(self.worker.owned_handle, self.handle)
        self.assertEqual(self.worker.state['speech_cleanup_error'], 'OSError')
        transport.speak.assert_not_called()
        self.handle.close.assert_not_called()
        speech.stop.side_effect = None
        self.assertTrue(self.worker.pause(speech_timeout=.01))
        transport.speak.assert_called_once()

    def test_output_completion_does_not_lose_retention_when_trace_recording_fails(self):
        transport = self.real_speech_transport()
        self.worker.start_cycle()
        speech = self.worker.speech
        self.retain_speech_cleanup(speech, transport)
        self.worker.deliver([SpeechMessage('finished', 50, 'finished')])
        self.wait_for(lambda: any(t == 'finished' for t, _ in transport.spoken))
        transport.speak.reset_mock()
        old_append = self.worker.store.append.side_effect
        self.worker.store.append.side_effect = OSError('invented trace failure')
        # Trace I/O errors degrade in memory so speech cleanup finishes and handle stays retained.
        self.assertTrue(self.worker.pause(speech_timeout=1))
        self.assertTrue(self.worker.state['trace_degraded'])
        self.assertEqual(self.worker.state['trace_error'], 'OSError')
        self.assertIsNone(self.worker.speech)
        self.handle.close.assert_not_called()
        self.worker.store.append.side_effect = old_append

    def test_queue_gets_current_engine_and_exact_retained_owner_validation(self):
        transport = self.real_speech_transport()
        self.worker.start_cycle()
        speech = self.worker.speech
        self.retain_speech_cleanup(speech, transport)
        item = SpeechMessage('current', 50, 'current')
        self.assertEqual(speech.is_current.__self__, self.worker)
        self.assertTrue(speech.is_current(item))
        self.worker.controller.message_is_current.assert_called_with(item)
        self.handle.matches.assert_called_with(self.identity)
        self.handle.matches.return_value = False
        self.assertEqual(speech.enqueue([item])['accepted'], 0)
        self.handle.matches.return_value = True
        self.handle.probe.return_value = {'identity': self.identity, 'status': 'exited', 'running': False,
                                         'handle_verified': True, 'signaled': True, 'exit_code': 0}
        self.assertEqual(speech.enqueue([item])['accepted'], 0)

    def test_poll_refreshes_without_messages_and_after_journal_continuity_loss(self):
        self.worker.start_cycle()
        speech = self.attach_mock_speech()
        self.worker.readers = [('journal', Mock(poll_samples=Mock(return_value=[]), drain_diagnostics=Mock(return_value=[
            {'code': 'journal_rewritten', 'after_revision': 0}])))]
        sequence = []
        self.worker.engine.invalidate_official_source.side_effect = lambda *args: sequence.append('invalidated')
        speech.refresh.side_effect = lambda: sequence.append('refreshed') or {'recovery_required': False}
        self.worker.poll()
        self.assertEqual(sequence, ['invalidated', 'refreshed'])
        speech.enqueue.assert_called_once_with([])

    def test_refresh_distinguishes_not_submitted_delivery_failure_from_unverified_cleanup(self):
        self.worker.start_cycle()
        speech = self.attach_mock_speech()
        self.worker.state['nvda'] = 'available'
        speech.drain_results.return_value = [{'kind': 'speech_finished', 'cleanup_verified': True,
                                            'result': {'outcome': 'not_submitted'}}]
        self.worker.refresh_speech()
        self.assertEqual(self.worker.state['nvda'], 'delivery_failed')
        self.assertFalse(self.worker.state['speech_output']['recovery_required'])
        self.worker.state['nvda'] = 'available'
        speech.refresh.return_value = {'recovery_required': True, 'worker_alive': False, 'complete': False}
        speech.drain_results.return_value = [{'kind': 'speech_finished', 'cleanup_verified': False,
                                            'result': {'outcome': 'unverified'}}]
        with self.assertRaises(RuntimeError):
            self.worker.refresh_speech()
        self.assertEqual(self.worker.state['nvda'], 'delivery_failed')
        self.assertTrue(self.worker.state['speech_output']['recovery_required'])
        self.worker.transport.speak.assert_not_called()

    def test_priority_batch_is_enqueued_whole_before_worker_can_select(self):
        transport = self.real_speech_transport(block_speak=True)
        self.worker.start_cycle()
        speech = self.worker.speech
        self.retain_speech_cleanup(speech, transport)
        transport.spoken.clear()
        self.worker.deliver([SpeechMessage('info', 10, 'info'), SpeechMessage('warning', 80, 'warning'),
                             SpeechMessage('critical', 100, 'critical')])
        transport.release_all()
        self.wait_for(lambda: len(transport.spoken) >= 3)
        texts = [t for t, _ in transport.spoken]
        self.assertEqual(texts[:3], ['critical', 'warning', 'info'])

    def test_default_provider_uses_unified_ui_provider(self):
        from elite_access.ui import UIProvider
        with patch.object(UIProvider, 'start'), patch.object(UIProvider, 'stop', return_value=ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='ok')):
            w = product.ProductWorker(self.config, input_observer_factory=FakeObserver)
            w.session.mkdir(parents=True, exist_ok=True)
            w.install = self.worker.install
            w.signature = self.worker.signature
            w.owned_handle = self.handle
            w.state.update(game=self.identity, game_owned=True, owned_game_handle_retained=True,
                           phase=product.PRODUCT_STOPPED, build_id=self.worker.install['build_id'])
            w.store = self.worker.store
            self.assertTrue(w.start_cycle())
            self.assertIsInstance(w.provider, UIProvider)
            self.assertTrue(w.pause())

    def test_official_reader_continuity_breaks_invalidate_only_their_source(self):
        self.worker.start_cycle()
        journal = Mock(poll_samples=Mock(return_value=[]), drain_diagnostics=Mock(return_value=[
            {'code': 'journal_read_failed', 'after_revision': 0}, {'code': 'journal_rewritten', 'after_revision': 0}]))
        status = Mock(poll_samples=Mock(return_value=[]), drain_diagnostics=Mock(return_value=[
            {'code': 'invalid_status_snapshot', 'after_revision': 0}]))
        self.worker.readers = [('journal', journal), ('status', status)]
        self.worker.poll()
        self.assertEqual([call.args for call in self.worker.engine.invalidate_official_source.call_args_list],
                         [('journal', 'journal_read_failed'), ('journal', 'journal_rewritten'),
                          ('status', 'invalid_status_snapshot')])

    def test_old_generation_menu_packet_is_not_forwarded(self):
        self.worker.start_cycle()
        old = replace(self.worker.context, generation=self.worker.context.generation - 1)
        self.worker.provider = Mock(poll=Mock(return_value=[MenuObservation(old, 'menu', {}, common.now())]))
        with self.assertRaisesRegex(RuntimeError, '관측 세대'):
            self.worker.poll()
        self.assertFalse(any(row['source'] == 'native' for row in self.records))

    def test_forged_research_command_files_are_rejected_by_worker(self):
        for index, kind in enumerate(('key', 'binding', 'focus', 'close', 'capture', 'ui-event', 'observation', 'progress')):
            command = self.command(kind, id=f'{index:032x}')
            receipt_path = self.queue(command)
            self.worker.process_commands()
            self.assertFalse(json.loads(receipt_path.read_text(encoding='utf-8'))['success'])
        self.desktop.assert_not_called()
        self.acquire.assert_not_called()

    def test_direct_file_without_product_mode_is_rejected(self):
        command = self.command('resume')
        command.pop('mode')
        receipt_path = self.queue(command)
        self.worker.process_commands()
        self.assertFalse(json.loads(receipt_path.read_text(encoding='utf-8'))['success'])
        self.engine_class.assert_not_called()

    def test_old_generation_and_old_request_are_rejected(self):
        for change in ({'generation': 99}, {'created_at': (datetime.now(timezone.utc) - timedelta(seconds=11)).isoformat()}):
            with self.assertRaises(RuntimeError):
                product.validate_product_command(self.command('resume', **change), self.worker.state)

    def test_more_than_256_handled_files_do_not_starve_later_stop(self):
        for index in range(257):
            name = f'{index:032x}'
            self.queue(self.command('announce', id=name))
            self.worker.handled.add(name + '.json')
        receipt_path = self.queue(self.command('stop', id='f' * 32))
        self.worker.process_commands()
        self.assertTrue(json.loads(receipt_path.read_text(encoding='utf-8'))['success'])

    def test_invalid_json_does_not_escape_receipt_failure(self):
        path = self.worker.session / 'commands' / ('a' * 32 + '.json')
        path.parent.mkdir()
        path.write_text('{', encoding='utf-8')
        self.worker.process_commands()
        self.assertFalse(json.loads((self.worker.session / 'receipts' / path.name).read_text(encoding='utf-8'))['success'])

    def test_resume_provider_failure_cleans_partial_start(self):
        provider = Mock()
        provider.start.side_effect = RuntimeError('injected start failure')
        provider.stop.return_value = ProviderStopProof(no_attach_verified=True, recovery_required=False)
        self.worker.provider_factory = lambda: provider
        receipt_path = self.queue(self.command('resume'))
        self.worker.process_commands()
        self.assertFalse(json.loads(receipt_path.read_text(encoding='utf-8'))['success'])
        provider.stop.assert_called_once()
        self.assertFalse(self.worker.state['product_running'])

    def test_resume_reader_failure_does_not_stick_in_starting(self):
        receipt_path = self.queue(self.command('resume'))
        with patch.object(official_readers, 'JournalTailer', side_effect=OSError('injected reader construction failure')):
            self.worker.process_commands()
        self.assertFalse(json.loads(receipt_path.read_text(encoding='utf-8'))['success'])
        self.assertEqual(self.worker.state['phase'], product.PRODUCT_STOPPED)

    def test_stop_while_provider_starts_cancels_before_output_or_hotkeys(self):
        provider = Mock()
        provider.start.side_effect = lambda *args, **kw: kw['stop'].set()
        provider.status.return_value = UnavailableMenuProvider().status()
        provider.stop.return_value = UnavailableMenuProvider().stop()
        self.worker.provider_factory = lambda: provider
        self.assertFalse(self.worker.start_cycle())
        self.assertEqual(self.worker.state['phase'], product.PRODUCT_STOPPED)
        self.transport_class.assert_not_called()
        self.hotkeys_class.assert_not_called()

    def test_launcher_play_and_new_handle_use_verified_launch_flow(self):
        self.worker.owned_handle = None
        proof = {'verified': True, 'parent_link_verified': True, 'game': self.identity}
        self.desktop.return_value.launcher.return_value = {'pid': 12, 'creation': 100, 'path': 'fixture-launcher'}
        self.desktop.return_value.call.return_value = {'kind': 'launcher', 'button': 'Play', 'enabled': True,
            'product': 'Elite Dangerous: Horizons (FORC-FDEV-DO-38-IN-40)'}
        self.acquire.return_value = self.handle
        proc_mock = Mock(side_effect=[[], [], [self.identity]])
        with patch.object(session_bootstrap, 'discover_install', return_value=self.worker.install), \
             patch.object(session_bootstrap, 'read_bindings', return_value={}), \
             patch.object(session_bootstrap, 'TraceStore', return_value=self.worker.store), \
             patch.object(session_bootstrap, 'processes', proc_mock), \
             patch.object(game_attach, 'processes', proc_mock), \
             patch.object(common, 'game_launch_provenance', return_value=proof) as provenance:
            self.worker.bootstrap()
        self.assertEqual([call.args[0] for call in self.desktop.return_value.call.call_args_list], ['inspect', 'play'])
        provenance.assert_called_once_with(self.identity, self.worker.state['launch'], str(self.exe))
        self.acquire.assert_called_once_with(self.identity, launch=self.worker.state['launch'], provenance=proof)
        self.assertTrue(self.worker.state['game_owned'])

    def test_stop_during_final_build_check_prevents_play(self):
        self.worker.owned_handle = None
        self.desktop.return_value.launcher.return_value = {'pid': 12, 'creation': 100, 'path': 'fixture-launcher'}
        self.desktop.return_value.call.return_value = {
            'kind': 'launcher',
            'product': 'Elite Dangerous: Horizons (FORC-FDEV-DO-38-IN-40)',
            'button': 'Play',
            'enabled': True,
        }
        calls = []
        def verify(*args):
            calls.append(1)
            if len(calls) == 2:
                self.worker.stop.set()
            return self.worker.signature
        with patch.object(session_bootstrap, 'discover_install', return_value=self.worker.install), \
             patch.object(session_bootstrap, 'read_bindings', return_value={}), \
             patch.object(session_bootstrap, 'TraceStore', return_value=self.worker.store), \
             patch.object(common, 'verify_executable', side_effect=verify):
            self.worker.bootstrap()
        self.assertEqual([call.args[0] for call in self.desktop.return_value.call.call_args_list], ['inspect'])
        self.acquire.assert_not_called()
        self.assertNotIn('launch', self.worker.state)

    def test_exact_login_observation_requests_user_without_play_or_adoption(self):
        self.worker.owned_handle = None
        self.desktop.return_value.launcher.return_value = {'pid': 12, 'creation': 100, 'path': 'fixture-launcher'}
        self.desktop.return_value.call.return_value = {'kind': 'launcher_login_required',
                                                      'button': 'log in', 'enabled': True}
        with patch.object(session_bootstrap, 'discover_install', return_value=self.worker.install), \
             patch.object(session_bootstrap, 'read_bindings', return_value={}), \
             patch.object(session_bootstrap, 'TraceStore', return_value=self.worker.store), \
             patch.object(self.worker, 'notice') as notice:
            with self.assertRaisesRegex(RuntimeError, '^launcher_authentication_required$'):
                self.worker.bootstrap()
        self.assertEqual([call.args[0] for call in self.desktop.return_value.call.call_args_list], ['inspect'])
        self.assertEqual(self.worker.state['required_user_action'], 'launcher_login')
        self.assertEqual(self.worker.state['phase'], 'authentication_required')
        self.assertNotIn('launch', self.worker.state)
        self.acquire.assert_not_called()
        self.assertTrue(any('직접 로그인' in call.args[0] for call in notice.call_args_list))

    def test_three_cycles_in_worker_keep_game_alive_until_independent_exit(self):
        # This is a mocked lifecycle regression, not three actual game runs.
        transitions = []
        original = self.worker.process_commands
        counter = 0
        def commands():
            nonlocal counter
            counter += 1
            if self.worker.state['phase'] == product.PRODUCT_ACTIVE:
                self.queue(self.command('stop', id=f'{counter:032x}'))
            elif self.worker.state['phase'] == product.PRODUCT_STOPPED:
                self.handle.close.assert_not_called()
                transitions.append(self.worker.state['generation'])
                if self.worker.state['generation'] == 3:
                    self.handle.probe.return_value = {'identity': self.identity, 'status': 'exited',
                        'running': False, 'handle_verified': True, 'signaled': True, 'exit_code': 0}
                else:
                    self.queue(self.command('resume', id=f'{counter:032x}'))
            original()
        with patch.object(self.worker, 'bootstrap'), patch.object(self.worker, 'process_commands', side_effect=commands):
            self.worker.run()
        self.assertEqual(transitions, [1, 2, 3])
        self.assertEqual(self.engine_class.call_count, 3)
        self.handle.close.assert_called_once()
        self.handle.request_termination.assert_not_called()
        self.desktop.assert_not_called()
        self.assertEqual(self.worker.state['phase'], 'closed')

    def test_product_cannot_adopt_an_existing_game_from_saved_identity(self):
        self.worker.owned_handle = None
        with patch.object(session_bootstrap, 'discover_install', return_value=self.worker.install), \
             patch.object(session_bootstrap, 'read_bindings', return_value={}), \
             patch.object(session_bootstrap, 'TraceStore', return_value=Mock(path='fixture-trace')), \
             patch.object(session_bootstrap, 'processes', return_value=[self.identity]):
            with self.assertRaisesRegex(RuntimeError, '보유 관리자가 없는 기존 게임'):
                self.worker.bootstrap()
        self.acquire.assert_not_called()
        self.desktop.assert_not_called()

    def test_coordinator_lock_prevents_second_mode_before_bootstrap(self):
        with FileLease(self.root / 'runtime' / 'coordinator.lock'), patch.object(self.worker, 'bootstrap') as boot:
            with self.assertRaises(TraceBusyError):
                self.worker.run()
        boot.assert_not_called()

    def attach_current_provider(self):
        from elite_access.current_menu_provider import CurrentMenuProvider
        class SyntheticCurrent(CurrentMenuProvider):
            def start(inner, context, *, owned_handle, stop):
                inner._context, inner._owned_handle, inner._host_stop = context, owned_handle, stop
                inner.allowed, inner.marked, inner.messages = [], [], []
                inner.pending = False
                inner._host()  # Host token must be established before start.
            def message_is_current(inner, message):
                return any(item is message for item in inner.allowed)
            def message_started(inner, message):
                inner.marked.append(message)
            def poll_messages(inner, *, verified_only=False):
                result, inner.messages = inner.messages, []
                return result
            def repeat_messages(inner):
                return inner.allowed[:1]
            def status(inner):
                return {'ready': False, 'text': 'synthetic partial text', 'product_eligible': False,
                    'worker_alive': inner.pending,
                    'reason': 'stop_requested' if inner.pending else 'partial_current_focus'}
            def stop(inner):
                inner.allowed.clear()
                return (ProviderStopProof(pending_jobs=1, detail='worker_still_running') if inner.pending
                        else ProviderStopProof(no_attach_verified=True, recovery_required=False))
        provider = SyntheticCurrent(self.root, host_check=self.worker.acquisition_host_check)
        self.worker.provider_factory = lambda: provider
        self.worker.acquisition_factory = Mock(side_effect=AssertionError('second collector forbidden'))
        self.assertTrue(self.worker.start_cycle())
        self.addCleanup(self.worker.pause)
        return provider

    def current_message(self):
        from elite_access.protocol import SpeechLease
        now = datetime.now(timezone.utc)
        return SpeechMessage('Controls', 50, 'current_fixture', lease=SpeechLease(
            self.worker.context.build_id, self.worker.context.session_id,
            self.worker.context.generation, 'current_menu', 1,
            now.isoformat(), (now + timedelta(seconds=5)).isoformat()))

    def test_current_provider_owns_only_collector_and_foreign_message_cannot_use_engine(self):
        provider = self.attach_current_provider()
        self.worker.acquisition_factory.assert_not_called()
        message = self.current_message()
        self.assertFalse(self.worker.message_is_current(message))
        provider.allowed.append(message)
        self.assertTrue(self.worker.message_is_current(message))
        self.assertFalse(self.worker.message_is_current(replace(message)))
        self.controller_class.return_value.message_is_current.assert_not_called()
        self.exe.write_bytes(b'changed build after certificate')
        with self.assertRaises(RuntimeError):
            self.worker.message_is_current(message)

    def test_current_provider_gap_refreshes_speech_without_new_text_or_native_enrollment(self):
        provider = self.attach_current_provider()
        self.worker.readers = []
        message = self.current_message()
        provider.allowed.append(message); provider.messages.append(message)
        output = self.attach_mock_speech()
        self.worker.poll()
        output.enqueue.assert_called_once_with([message])
        self.assertFalse(any(row['source'] == 'native' for row in self.records))
        self.worker.message_started(message)
        self.assertEqual(provider.marked, [message])
        provider.allowed.clear()
        self.worker.poll()
        self.assertGreaterEqual(output.refresh.call_count, 2)
        self.assertFalse(self.worker.message_is_current(message))

    def test_verified_menu_is_delivered_between_idle_journal_files_only_once(self):
        provider = self.attach_current_provider()
        output = self.attach_mock_speech()
        message = self.current_message()
        provider.allowed.append(message)
        journal = Mock(spec=JournalTailer)
        journal.drain_diagnostics.return_value = []

        def read_journal(*, idle_checkpoint):
            output.enqueue.assert_not_called()
            provider.messages.append(message)
            idle_checkpoint()
            output.enqueue.assert_called_once_with([message])
            idle_checkpoint()
            output.enqueue.assert_called_once_with([message])
            return []

        journal.poll_samples.side_effect = read_journal
        self.worker.readers = [('journal', journal)]
        self.worker.poll()
        self.assertEqual([row['payload']['text'] for row in self.records
                          if row['kind'] == 'speech_prepared'], ['Controls'])

    def test_waiting_menu_does_not_overtake_official_samples_already_collected(self):
        provider = self.attach_current_provider()
        output = self.attach_mock_speech()
        menu = self.current_message()
        provider.allowed.append(menu)
        official = SpeechMessage('Journal message', 80, 'journal_fixture')
        directory = self.root / 'journals'
        directory.mkdir()
        journal = JournalTailer(directory)
        self.worker.readers = [('journal', journal)]
        for index, name in enumerate(('Fileheader', 'LoadGame')):
            payload = {'event': name, 'timestamp': common.now()}
            (directory / f'Journal.0{index}.log').write_text(json.dumps(payload) + '\n', encoding='utf-8')

        def sample_and_publish_menu(*args, **kwargs):
            sample = original_sample(*args, **kwargs)
            if sample.payload['event'] == 'Fileheader':
                provider.messages.append(menu)
            return sample

        original_sample = journal._sample
        self.worker.controller.consume_official.side_effect = ([], [official])
        with patch.object(journal, '_sample', side_effect=sample_and_publish_menu):
            self.worker.poll()
        self.assertEqual([args.args[0] for args in output.enqueue.call_args_list], [[official], [menu]])
        self.assertEqual([row['kind'] for row in self.records if row['source'] == 'journal'],
                         ['Fileheader', 'LoadGame'])

    def test_current_provider_pending_cleanup_keeps_original_host_and_blocks_resume(self):
        provider = self.attach_current_provider()
        provider.pending = True
        self.assertFalse(self.worker.pause())
        self.assertTrue(self.worker.state['cleanup_pending'])
        self.assertEqual(self.worker.state['cleanup_state'], 'pending')
        self.assertIs(self.worker.provider, provider)
        self.assertIs(self.worker.owned_handle, self.handle)
        with self.assertRaises(RuntimeError):
            self.worker.start_cycle()
        self.handle.close.assert_not_called()
        self.handle.request_termination.assert_not_called()
        provider.pending = False
        self.assertTrue(self.worker.pause())

    def test_current_repeat_keeps_official_states_and_replaces_unknown_menu_only(self):
        provider = self.attach_current_provider()
        message = self.current_message(); provider.allowed.append(message)
        state = SpeechMessage('Fuel 0.42', 40, 'repeat:status')
        unknown = SpeechMessage('unknown', 50, 'repeat:menu_unknown')
        self.controller_class.return_value.handle_command.return_value = [unknown, state]
        self.assertEqual(self.worker.command_messages('repeat'), [state, message])

    def test_deliver_enqueues_speech_before_recording_trace(self):
        self.worker.start_cycle()
        speech = self.attach_mock_speech()
        order = []
        orig_append = self.worker.store.append.side_effect

        def track_append(source, kind, payload, observed_at=None):
            if kind in ('speech_prepared', 'speech_queued'):
                order.append(kind)
            return orig_append(source, kind, payload, observed_at=observed_at)

        self.worker.store.append.side_effect = track_append
        speech.enqueue.side_effect = lambda items: (order.append('enqueue'), {'accepted': len(items), 'pending': len(items), 'accepting': True})[1]
        self.worker.deliver([SpeechMessage('Fast', 50, 'fast')])
        self.assertEqual(order, ['enqueue', 'speech_prepared', 'speech_queued'])

    def test_poll_throttles_journal_and_status_when_enabled_with_immediate_first_poll(self):
        self.worker.start_cycle()
        journal = Mock(poll_samples=Mock(return_value=[]), drain_diagnostics=Mock(return_value=[]), reader_run_id='a' * 32)
        status = Mock(poll_samples=Mock(return_value=[]), drain_diagnostics=Mock(return_value=[]), reader_run_id='b' * 32)
        self.worker.readers = [('journal', journal), ('status', status)]
        now = [100.0]
        with patch.object(time, 'monotonic', side_effect=lambda: now[0]):
            # First throttled poll runs both immediately.
            self.worker.poll(throttle_official=True)
            self.assertEqual((journal.poll_samples.call_count, status.poll_samples.call_count), (1, 1))
            # 20ms later: neither due.
            now[0] += 0.02
            self.worker.poll(throttle_official=True)
            self.assertEqual((journal.poll_samples.call_count, status.poll_samples.call_count), (1, 1))
            # +40ms (60ms total): status due (>=50ms), journal still throttled (<150ms).
            now[0] += 0.04
            self.worker.poll(throttle_official=True)
            self.assertEqual((journal.poll_samples.call_count, status.poll_samples.call_count), (1, 2))
            # +100ms (160ms total): both due.
            now[0] += 0.10
            self.worker.poll(throttle_official=True)
            self.assertEqual((journal.poll_samples.call_count, status.poll_samples.call_count), (2, 3))

    def test_worker_thread_message_is_current_uses_cached_liveness_without_state_mutation(self):
        self.worker.start_cycle()
        self.handle.probe.reset_mock()
        self.handle.matches.reset_mock()
        msg = SpeechMessage('current', 50, 'fixture')
        result = []

        def worker_check():
            result.append(self.worker.message_is_current(msg))

        th = threading.Thread(target=worker_check)
        th.start()
        th.join(1.0)
        self.assertEqual(result, [True])
        # Worker thread must NOT call retained_game() -> handle.probe/matches or mutate state.
        self.handle.probe.assert_not_called()
        self.handle.matches.assert_not_called()

    def test_escape_aligned_callback_queues_for_main_thread_poll(self):
        self.worker.start_cycle()
        speech = self.attach_mock_speech()
        self.worker._escape_align_active = True
        self.worker._escape_align_is_jump = True
        aligned_msg = SpeechMessage('도약 목표 정렬 완료', 60, 'flight:escape_vector_aligned')
        self.worker.engine.make_message.return_value = aligned_msg

        # Invoke from background worker thread (like CompassAlignAssist._run).
        th = threading.Thread(target=self.worker._on_escape_aligned)
        th.start()
        th.join(1.0)
        # Must NOT deliver or record directly on the background thread!
        speech.enqueue.assert_not_called()
        self.assertFalse(any(r['kind'] == 'escape_vector_aligned' for r in self.records))

        # Main thread poll() drains the queue, delivers speech, and records event.
        self.worker.readers = []
        self.worker.poll()
        self.assertTrue(any(call.args[0] == [aligned_msg] for call in speech.enqueue.call_args_list))
        self.assertTrue(any(r['kind'] == 'escape_vector_aligned' for r in self.records))

    def test_sync_dashboard_context_gates_on_catalog_revision(self):
        from elite_access.accessibility import AccessibilityEngine
        self.worker.start_cycle()
        real_engine = AccessibilityEngine(
            expected_build_id=self.worker.install['build_id'],
            expected_session_id=self.config['session_id'],
        )
        self.worker.engine = real_engine
        self.worker._last_dashboard_sync_key = None
        read_count = {'n': 0}
        orig_read = real_engine.read_state

        def counted_read(*args, **kwargs):
            read_count['n'] += 1
            return orig_read(*args, **kwargs)

        with patch.object(real_engine, 'read_state', side_effect=counted_read), \
                patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
            self.worker._sync_dashboard_context()
            first = read_count['n']
            self.assertGreater(first, 0)
            # Unchanged catalog_revision and context -> gated fast return, 0 read_state calls.
            self.worker._sync_dashboard_context()
            self.assertEqual(read_count['n'], first)
            # State update bumps catalog_revision -> re-syncs immediately.
            real_engine.consume(Observation(
                self.worker.install['build_id'], self.config['session_id'], 1, common.now(),
                'status', 'Status', {'event': 'Status', 'timestamp': common.now(), 'Flags': 1 << 24, 'GuiFocus': 1},
            ))
            self.worker._sync_dashboard_context()
            self.assertGreater(read_count['n'], first)

    def test_poll_owner_verified_still_routes_observer_error_and_exit_transition_through_retained_game(self):
        # 1. Derivative observer error with game actually exited -> pauses with game_exited even when _owner_verified=True.
        self.attach_current_provider()
        self.worker.input_observer.gate.fail('input_original_owner_changed')
        self.handle.probe.return_value.update(status='exited', running=False, signaled=True, exit_code=0)
        self.worker.poll(_owner_verified=True)
        self.assertEqual(self.worker.state['stop_reason'], 'game_exited')
        self.assertFalse(self.worker.state['product_running'])
        self.assertIsNone(self.worker.state['last_error'])

        # 2. Pending owner_exit_transition -> publishes PRODUCT_OWNER_EXIT_PENDING even when _owner_verified=True.
        self.handle.probe.return_value.update(status='running', running=True, signaled=False, exit_code=None)
        self.attach_current_provider()
        self.worker.input_observer.owner_exit_transition = {'status': 'pending'}
        self.worker.poll(_owner_verified=True)
        self.assertEqual(self.worker.state['phase'], product.PRODUCT_OWNER_EXIT_PENDING)

    def test_spatial_beacon_lazy_init_failure_disables_align_streaming_and_announces_once(self):
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.spatial_beacon import SpatialCompassBeacon
        from elite_access.ui import UIProvider

        class _NullReader:
            def read_focus(self, context, *, gui_focus):
                return None

            def read_compass(self, context):
                return None

            def close(self):
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')

        ui_provider = UIProvider(
            self.root,
            host_check=self.worker.acquisition_host_check,
            _reader_factory=lambda _p: _NullReader(),
        )
        self.worker.provider_factory = lambda: ui_provider
        self.assertTrue(self.worker.start_cycle())
        self.addCleanup(self.worker.pause)

        real_engine = AccessibilityEngine(
            expected_build_id=self.worker.install['build_id'],
            expected_session_id=self.config['session_id'],
        )
        self.worker.engine = real_engine
        self.worker.controller = AssistiveController(real_engine, mode='product')
        speech = self.attach_mock_speech()

        allow_fail = threading.Event()
        failed_evt = threading.Event()
        self.addCleanup(allow_fail.set)

        def failing_backend(*, solid_wav, chime_wav):
            allow_fail.wait(2.0)
            failed_evt.set()
            raise RuntimeError('no_audio_device')

        self.worker.spatial_beacon = SpatialCompassBeacon(backend_factory=failing_backend, lazy_init=True)
        with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
            # Toggle ON -> returns True immediately under lazy_init=True, enabling align + streaming
            # while background backend init is still pending.
            self.worker._handle_compass_beacon_toggle()
            self.assertTrue(self.worker.compass_align.status()['enabled'])
            self.assertTrue(ui_provider._compass_streaming)

            allow_fail.set()
            self.assertTrue(failed_evt.wait(2.0))
            self.wait_for(lambda: self.worker.spatial_beacon.status().get('backend_error') == 'RuntimeError')
            self.assertTrue(self.worker.compass_align.status()['enabled'])
            self.assertTrue(ui_provider._compass_streaming)

            speech.enqueue.reset_mock()
            # Next sync detects backend_error -> disables align & streaming and announces once.
            self.worker._sync_dashboard_context()
            self.assertFalse(self.worker.compass_align.status()['enabled'])
            self.assertFalse(ui_provider._compass_streaming)
            error_notices = [
                m.text for call in speech.enqueue.call_args_list for m in call.args[0]
                if '오디오를 시작할 수 없습니다' in m.text
            ]
            self.assertEqual(len(error_notices), 1)

            # Subsequent syncs must NOT repeat the error notice!
            speech.enqueue.reset_mock()
            self.worker._sync_dashboard_context()
            self.worker._sync_dashboard_context()
            repeat_notices = [
                m.text for call in speech.enqueue.call_args_list for m in call.args[0]
                if '오디오를 시작할 수 없습니다' in m.text
            ]
            self.assertEqual(repeat_notices, [])

    def test_product_worker_orbital_wiring_terrain_chime_pullup_suppression_and_compass_context(self):
        from datetime import datetime, timezone
        import queue
        from types import SimpleNamespace

        from elite_access.accessibility import AccessibilityEngine
        from elite_access.attitude_monitor import AttitudeSpeechMonitor
        from elite_access.planetary_monitor import PlanetaryFlightMonitor
        from elite_access.runtime import ProductWorker
        from elite_access.trace import Observation

        def _orb(*, pitch=0.0, roll=0.0, lg_shown=False, lg_state=0, suitable=False, locked=False):
            return SimpleNamespace(
                active=True, pitch_deg=pitch, roll_deg=roll, gravity_g=0.41,
                landing_guide_shown=lg_shown, landing_guide_state=lg_state,
                suitable_terrain=suitable, landing_locked=locked,
            )

        class _FakeBeacon:
            def __init__(self):
                self.orbitals = []
                self.terrain_chimes = 0

            def update_orbital(self, snap):
                self.orbitals.append(snap)

            def notify_terrain_ready(self):
                self.terrain_chimes += 1

        class _FakeAlign:
            def __init__(self):
                self.contexts = []

            def update_context(self, **kwargs):
                self.contexts.append(kwargs)

        engine = AccessibilityEngine()
        now = datetime(2026, 11, 29, 8, 40, 0, tzinfo=timezone.utc)
        engine.consume(Observation('b', 's', 1, now.isoformat(), 'status', 'Status', {
            'event': 'Status', 'timestamp': now.isoformat(),
            'Flags': (1 << 24) | (1 << 2) | (1 << 21),  # InMainShip | LandingGear | HasLatLong
            'BodyName': 'Dromi 3 a', 'Altitude': 40, 'Heading': 40,
            'Latitude': 3.96, 'Longitude': -73.35,
        }))

        w = ProductWorker.__new__(ProductWorker)
        w.engine = engine
        w.controller = SimpleNamespace(verbosity='normal')
        w.provider = None
        w.input_observer = None
        w.dashboard_gate = None
        w.state = {'game': None}
        w.stop = threading.Event()
        w._orbital_samples = queue.SimpleQueue()
        w.attitude_monitor = AttitudeSpeechMonitor()
        w.planetary_monitor = PlanetaryFlightMonitor()
        w.horizon_beacon = _FakeBeacon()
        w.compass_align = _FakeAlign()
        w._horizon_error_announced = False
        w._orbital_hud_live = False
        w._last_orbital_pitch_deg = None
        w._orbital_hold_level = False
        w._last_orbital_body_name = None
        delivered = []
        recorded = []
        w.deliver = lambda msgs: delivered.extend(msgs)
        w.record = lambda src, kind, payload: recorded.append((src, kind, payload))

        # 1. _on_orbital_sample updates compass_align & horizon_beacon live
        s1 = _orb(pitch=-32.0, roll=0.0, lg_shown=True, lg_state=3, suitable=False)
        w._on_orbital_sample(s1)
        self.assertTrue(w._orbital_hud_live)
        self.assertEqual(w._last_orbital_pitch_deg, -32.0)
        self.assertEqual(w.compass_align.contexts[-1], {'orbital_active': True, 'orbital_pitch_deg': -32.0})
        self.assertEqual(len(w.horizon_beacon.orbitals), 1)
        w._poll_attitude_monitor()
        delivered.clear()

        # 2. Transition to suitable flat terrain fires terrain_ready_chime + landing cue
        s2 = _orb(pitch=0.0, roll=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True)
        w._on_orbital_sample(s2)
        w._poll_attitude_monitor()
        self.assertEqual(w.horizon_beacon.terrain_chimes, 1)
        self.assertTrue(any('착륙 가능 지형' in m.text for m in delivered))
        self.assertTrue(any(k == 'planetary_cue' and p['terrain_chime'] for _, k, p in recorded))

    def test_orbital_reader_fast_fallback_and_status_hotkey_telemetry_ko_en(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.i18n import use_language
        from elite_access.runtime import ProductWorker
        from elite_access.trace import Observation
        from elite_access.ui.reader import _DefaultScaleformReader
        from native.scaleform.models import OrbitalHudSnapshot

        # 1. _DefaultScaleformReader.read_orbital falls back to fast_attitude=True when full read returns None.
        calls: list[bool] = []
        fast_snap = OrbitalHudSnapshot(active=True, pitch_deg=-34.0, roll_deg=1.0, heading_deg=195.0, validated=True)
        fake_handler = SimpleNamespace(
            read_orbital_hud=lambda _sess, *, game, cache, fast_attitude: (
                calls.append(fast_attitude) or (fast_snap if fast_attitude else None)
            ),
        )
        reader = _DefaultScaleformReader(Path.cwd())
        ctx = SimpleNamespace(pid=1234, creation=1, executable='EliteDangerous64.exe', build_id='b', session_id='s', generation=1)
        with patch('elite_access.ui.collector_loader._scaleform_handler', return_value=fake_handler), \
             patch.object(reader, '_ensure_session', return_value=(object(), object())):
            res = reader.read_orbital(ctx, fast_attitude=False, max_attempts=2)
        self.assertIsNotNone(res)
        self.assertIs(res[0], fast_snap)
        self.assertEqual(calls, [False, False, True])

        # 2. _handle_planetary_status_hotkey reports official Status.json altitude & heading when snapshot=None.
        engine = AccessibilityEngine()
        now = datetime.now(timezone.utc)
        engine.consume(Observation('b', 's', 1, now.isoformat(), 'status', 'Status', {
            'event': 'Status', 'timestamp': now.isoformat(),
            'Flags': (1 << 4) | (1 << 21) | (1 << 24),  # Supercruise | HasLatLong | InMainShip
            'BodyName': 'Dromi 3 a', 'Altitude': 1_475_082, 'Heading': 195,
            'Latitude': 66.46, 'Longitude': -120.34,
        }))
        w = ProductWorker.__new__(ProductWorker)
        w.engine = engine
        w.provider = None
        delivered = []
        recorded = []
        w.deliver = lambda msgs: delivered.extend(msgs)
        w.record = lambda src, kind, payload: recorded.append((src, kind, payload))

        for lang, expected_mode, expected_alt, expected_hdg in (
            ('ko', '궤도 크루즈', '고도 1.48Mm', '방위 195도'),
            ('en', 'Orbital cruise', 'Altitude 1.48Mm', 'Heading 195 degrees'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                delivered.clear()
                w._handle_planetary_status_hotkey()
                self.assertEqual(len(delivered), 1)
                self.assertIn('Dromi 3 a', delivered[0].text)
                self.assertIn(expected_mode, delivered[0].text)
                self.assertIn(expected_alt, delivered[0].text)
                self.assertIn(expected_hdg, delivered[0].text)

    def test_poll_ship_computer_monitor_provider_guard_and_ship_affiliation_allowlist_ko_en(self):
        from datetime import datetime, timezone
        import queue
        from types import SimpleNamespace
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.i18n import use_language
        from elite_access.runtime import ProductWorker
        from elite_access.ship_computer_monitor import ShipComputerMonitor
        from elite_access.trace import Observation
        from elite_access.ui import UIProvider
        from native.scaleform.models import ShipComputerSnapshot

        def _make_worker(*, with_provider: bool, blips=()):
            engine = AccessibilityEngine()
            now = datetime.now(timezone.utc)
            engine.consume(Observation('b', 's', 1, now.isoformat(), 'status', 'Status', {
                'event': 'Status', 'timestamp': now.isoformat(),
                'Flags': (1 << 24),  # InMainShip (normal space)
            }))
            w = ProductWorker.__new__(ProductWorker)
            w.engine = engine
            w.controller = SimpleNamespace(verbosity='normal')
            w.input_observer = None
            w.dashboard_gate = None
            w.state = {'game': None}
            w.stop = threading.Event()
            w._ship_computer_samples = queue.SimpleQueue()
            w.ship_computer_monitor = ShipComputerMonitor()
            w.proximity_beacon = None
            w.obstacle_advisor = None
            w._docking_computer_active = False
            w._awaiting_cockpit_location = False
            w._ship_destroyed = False
            w._last_generic_hud_message = None
            if with_provider:
                prov = UIProvider.__new__(UIProvider)
                rad_snap = SimpleNamespace(visible=True, blips=tuple(blips))
                prov.latest_radar_snapshot = lambda *, max_age_s=2.5: rad_snap
                w.provider = prov
            delivered = []
            w.deliver = lambda msgs: delivered.extend(msgs)
            w.record = lambda *_a, **_k: None
            w._sync_dashboard_context = lambda: None
            return w, delivered

        # 1. Missing `provider` attribute on lightweight ProductWorker harness must not raise AttributeError.
        w_no_prov, deliv_no_prov = _make_worker(with_provider=False)
        w_no_prov._ship_computer_samples.put(ShipComputerSnapshot(
            log_last_index=0, right_notification='Frame shift inhibited by a factor of 23: disruptive mass', validated=True,
        ))
        with use_language('ko'):
            w_no_prov._poll_ship_computer_monitor()
        self.assertEqual(len(deliv_no_prov), 1)
        self.assertIn('질량 방해 23배', deliv_no_prov[0].text)
        self.assertNotIn('주변 함선', deliv_no_prov[0].text)

        # 2. Blips with None / unknown / object_white / unresolved affiliation must stay neutral (not confirmed ship).
        for lang, expected_neutral, forbidden_ship in (
            ('ko', '질량 방해 23배', '주변 함선'),
            ('en', 'Mass disruption factor of 23', 'Nearby ship'),
        ):
            with self.subTest(case='unconfirmed', lang=lang), use_language(lang):
                w_unk, deliv_unk = _make_worker(
                    with_provider=True,
                    blips=(
                        SimpleNamespace(affiliation=None),
                        SimpleNamespace(affiliation='mystery_tag'),
                        SimpleNamespace(affiliation='object_white'),
                        SimpleNamespace(affiliation='unresolved'),
                    ),
                )
                w_unk._ship_computer_samples.put(ShipComputerSnapshot(
                    log_last_index=0, right_notification='Frame shift inhibited by a factor of 23: disruptive mass', validated=True,
                ))
                w_unk._poll_ship_computer_monitor()
                self.assertEqual(len(deliv_unk), 1)
                self.assertIn(expected_neutral, deliv_unk[0].text)
                self.assertNotIn(forbidden_ship, deliv_unk[0].text)

        # 3. Allowlisted ship affiliation (e.g. hostile_red / neutral_orange) confirms nearby ship wording.
        for lang, expected_ship in (
            ('ko', '주변 함선 질량 방해 23배'),
            ('en', 'Nearby ship mass disruption factor of 23'),
        ):
            with self.subTest(case='confirmed', lang=lang), use_language(lang):
                w_ship, deliv_ship = _make_worker(
                    with_provider=True,
                    blips=(SimpleNamespace(affiliation='hostile_red'),),
                )
                w_ship._ship_computer_samples.put(ShipComputerSnapshot(
                    log_last_index=0, right_notification='Frame shift inhibited by a factor of 23: disruptive mass', validated=True,
                ))
                w_ship._poll_ship_computer_monitor()
                self.assertEqual(len(deliv_ship), 1)
                self.assertIn(expected_ship, deliv_ship[0].text)

    def test_product_attach_existing_opens_readonly_without_launching_desktop(self):
        from elite_access.launcher_settings import LauncherSettings
        cfg = {
            **self.config,
            'attach_existing': True,
            'auto_launch': False,
            'exit_on_stop': True,
            'settings': LauncherSettings(verbosity='verbose', horizon_beacon_enabled=False).to_dict(),
        }
        worker = product.ProductWorker(cfg)
        worker.owned_handle = None
        ro_handle = Mock(
            can_terminate=False,
            can_read_memory=True,
            probe=Mock(return_value={'status': 'running', 'running': True, 'handle_verified': True, 'identity': self.identity}),
            matches=Mock(return_value=True),
        )
        with patch.object(session_bootstrap, 'discover_install', return_value=self.worker.install), \
             patch.object(session_bootstrap, 'read_bindings', return_value={}), \
             patch.object(session_bootstrap, 'TraceStore', return_value=Mock(path='fixture-trace')), \
             patch.object(session_bootstrap, 'processes', return_value=[self.identity]), \
             patch.object(common, 'verify_executable', return_value=self.worker.signature), \
             patch.object(OwnedProcessHandle, 'attach_readonly', return_value=ro_handle) as attach_ro, \
             patch.object(worker, 'prepare_output'):
            worker.bootstrap()
        attach_ro.assert_called_once_with(self.identity, expected_executable=self.worker.install['executable'])
        self.desktop.assert_not_called()
        self.assertIs(worker.owned_handle, ro_handle)
        self.assertEqual(worker.state['game_attach_mode'], 'attached_readonly')
        self.assertEqual(worker._initial_verbosity, 'verbose')
        self.assertFalse(worker._horizon_beacon_enabled)

    def test_product_exit_on_stop_closes_broker_without_terminating_game(self):
        self.worker._exit_on_stop = True
        self.worker.owned_handle = self.handle
        self.worker.state['game'] = self.identity
        self.worker.state['game_owned'] = True
        self.worker.signature = self.worker.signature
        self.handle.probe.return_value = {'status': 'running', 'running': True, 'handle_verified': True, 'identity': self.identity}

        def stop_on_first_cmd():
            self.worker.stop.set()

        with patch.object(self.worker, 'bootstrap'), \
             patch.object(self.worker, 'start_cycle', side_effect=lambda: self.worker.state.update(product_running=True, phase=product.PRODUCT_ACTIVE)), \
             patch.object(self.worker, 'process_commands', side_effect=stop_on_first_cmd), \
             patch.object(self.worker, 'poll', side_effect=lambda **kw: self.worker.stop.set()):
            self.worker.run()
        self.handle.close.assert_called_once()
        self.handle.request_termination.assert_not_called()
        self.assertEqual(self.worker.state['phase'], 'closed')

    def test_product_worker_applies_language_setting_on_init_and_apply_settings(self):
        from elite_access.launcher_settings import LauncherSettings

        prev = i18n.get_language_setting()
        self.addCleanup(i18n.set_language, prev)

        cfg = {**self.config, 'settings': LauncherSettings(language='en').to_dict()}
        worker = product.ProductWorker(cfg)
        self.assertEqual(i18n.current_language(), 'en')
        self.assertEqual(worker._language, 'en')

        worker.apply_settings(LauncherSettings(language='ko'))
        self.assertEqual(i18n.current_language(), 'ko')
        self.assertEqual(worker._language, 'ko')

        worker.apply_settings({'language': 'en'})
        self.assertEqual(i18n.current_language(), 'en')
        worker._drain_pending_settings()
        self.assertEqual(i18n.current_language(), 'en')

    def test_attitude_beacon_toggle_uses_numeric_level_check_in_ko_and_en(self):
        from types import SimpleNamespace
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.ui import UIProvider

        level_snap = SimpleNamespace(
            active=True, pitch_deg=0.4, roll_deg=-0.8,
            to_record=lambda: {'active': True, 'pitch_deg': 0.4, 'roll_deg': -0.8},
        )
        tilted_snap = SimpleNamespace(
            active=True, pitch_deg=12.0, roll_deg=-8.0,
            to_record=lambda: {'active': True, 'pitch_deg': 12.0, 'roll_deg': -8.0},
        )

        class _FakeBeacon:
            def __init__(self):
                self.enabled = False

            def set_enabled(self, flag):
                self.enabled = bool(flag)
                return self.enabled

            def update_orbital(self, snap):
                pass

            def update_context(self, **kwargs):
                pass

            def status(self):
                return {'enabled': self.enabled, 'backend_error': None}

        class _FakeOrbitalProvider(UIProvider):
            def __init__(self, snap):
                self._snap = snap

            def request_orbital_snapshot(self, *, timeout=0.5):
                return self._snap

        for lang, expected_level, expected_off in (
            ('ko', '수평 유도음 켜짐, 현재 완전 수평', '수평 유도음 꺼짐'),
            ('en', 'Horizon audio beacon on, currently dead level', 'Horizon audio beacon off'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                delivered = []
                w = product.ProductWorker.__new__(product.ProductWorker)
                w.engine = AccessibilityEngine()
                w.provider = _FakeOrbitalProvider(level_snap)
                w.horizon_beacon = _FakeBeacon()
                w._horizon_beacon_enabled = False
                w._horizon_error_announced = False
                w.owned_handle = None
                w.state = {}
                w.stop = threading.Event()
                w._sync_dashboard_context = lambda: None
                w._refresh_owner_after_blocking_call = lambda: True
                w.deliver = lambda msgs: delivered.extend(msgs)
                w.record = lambda *args, **kwargs: None

                w._handle_attitude_beacon_toggle()
                self.assertEqual(delivered[-1].text, expected_level)

                w._handle_attitude_beacon_toggle()
                self.assertEqual(delivered[-1].text, expected_off)

                # Non-level attitude does NOT hit dead-level branch even in EN
                w.provider = _FakeOrbitalProvider(tilted_snap)
                w._handle_attitude_beacon_toggle()
                self.assertNotIn('dead level', delivered[-1].text)
                self.assertNotIn('완전 수평', delivered[-1].text)

    def test_gui_focus_orrery_and_codex_forwarded_to_ui_provider_and_mutes_beacons(self):
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.ui import UIProvider

        class _NullReader:
            def read_focus(self, context, *, gui_focus, should_abort=None):
                return None

            def close(self):
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')

        ui_provider = UIProvider(
            self.root,
            host_check=self.worker.acquisition_host_check,
            _reader_factory=lambda _p: _NullReader(),
        )
        self.worker.provider_factory = lambda: ui_provider
        self.assertTrue(self.worker.start_cycle())
        self.addCleanup(self.worker.pause)

        real_engine = AccessibilityEngine(
            expected_build_id=self.worker.install['build_id'],
            expected_session_id=self.config['session_id'],
        )
        self.worker.engine = real_engine
        self.worker.controller = AssistiveController(real_engine, mode='product')
        fake_spatial = Mock(enabled=False, status=Mock(return_value={'enabled': False, 'backend_error': None}))
        fake_horizon = Mock(enabled=False, status=Mock(return_value={'enabled': False, 'backend_error': None}))
        self.worker.spatial_beacon = fake_spatial
        self.worker.horizon_beacon = fake_horizon

        seq = 0
        for focus in (8, 11):
            seq += 1
            real_engine.consume(Observation(
                self.worker.install['build_id'], self.config['session_id'], seq, common.now(),
                'status', 'Status', {
                    'event': 'Status', 'timestamp': common.now(),
                    'Flags': (1 << 24), 'GuiFocus': focus,
                },
            ))
            with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                self.worker._sync_dashboard_context()
            self.assertEqual(ui_provider._gui_focus, focus)
            self.assertFalse(self.worker._hud_monitor_active)
            self.assertFalse(self.worker._sc_monitor_active)
            self.assertFalse(self.worker._orbital_monitor_active)
            self.assertEqual(fake_spatial.update_context.call_args.kwargs['gui_focus'], focus)
            self.assertEqual(fake_horizon.update_context.call_args.kwargs['gui_focus'], focus)

    def test_product_runtime_english_parity_notices_and_errors(self):
        with use_language('en'):
            text_abort, prio = product.ProductWorker._post_jump_abort_notice('human_override')
            self.assertEqual(prio, 55)
            self.assertIn('Post-jump star avoidance cancelled', text_abort)

            self.worker.start_cycle()
            self.addCleanup(self.worker.pause)
            speech = self.attach_mock_speech()
            self.worker._escape_align_active = True
            self.worker._escape_align_is_jump = False
            self.worker._on_escape_aligned()
            self.worker.engine.make_message.side_effect = lambda text, p, k, **kw: SpeechMessage(text, p, k)
            self.worker._poll_escape_aligned()
            enqueued = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
            self.assertIn('Escape vector aligned', enqueued)

            self.worker._on_post_jump_complete('dethrottle_only')
            self.worker._poll_post_jump_complete()
            enqueued = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
            self.assertIn('Auto dethrottle complete', enqueued)

            with self.assertRaisesRegex(RuntimeError, 'older product observation generation'):
                product.validate_product_command(self.command('resume', generation=99), self.worker.state)

            notices = []
            with patch.object(self.worker, 'notice', side_effect=lambda txt, **kw: notices.append(txt)):
                self.worker.pause(reason='game_exited')
            self.assertTrue(any('Game exited; accessibility announcements stopped.' in n for n in notices))

    def test_boost_guard_and_docking_status_hotkey_wiring(self):
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.dashboard_input import DashboardKeyGate, VK_TAB
        from elite_access.trace import Observation
        from native.docking_bridge import DockingPadSnapshot

        self.assertTrue(self.worker.start_cycle())
        self.addCleanup(self.worker.pause)

        real_engine = AccessibilityEngine(
            expected_build_id=self.worker.install['build_id'],
            expected_session_id=self.config['session_id'],
        )
        # InMainShip (1<<24) | LandingGear (1<<2) -> triggers boost guard
        real_engine.consume(Observation(
            self.worker.install['build_id'], self.config['session_id'], self.worker.state['generation'], common.now(),
            'status', 'Status', {'event': 'Status', 'timestamp': common.now(), 'Flags': (1 << 24) | (1 << 2), 'GuiFocus': 0},
        ))
        self.worker.engine = real_engine
        self.worker.dashboard = ShipDashboard(real_engine)
        self.worker.controller = AssistiveController(real_engine, mode='product')
        self.worker.bindings = {'confirmed': True, 'actions_by_context': {'ship': {
            'UseBoostJuice': [{'key': 'Key_Tab', 'modifiers': []}],
        }}}
        self.worker._docking_pad_number = 31
        speech = self.attach_mock_speech()

        with use_language('ko'), patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
            self.worker._sync_dashboard_context()
            gstat = self.worker.dashboard_gate.status()
            self.assertTrue(gstat['boost_guard_active'])
            self.assertEqual(gstat['boost_guard_reason'], 'landing_gear')
            self.assertEqual(gstat['boost_guard_vk'], VK_TAB)

            # Pressing Tab once while landing gear is down blocks and announces warning
            self.assertTrue(self.worker.dashboard_gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
            self.worker._poll_dashboard()
            spoken = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
            self.assertTrue(any('부스트 차단' in s and '착륙장치' in s for s in spoken), spoken)

            # Docking pad snapshot -> ManualDockingMonitor cue + Left Alt + L summary
            # (pad cues require an active Journal DockingGranted).
            self.worker._docking_granted_active = True
            speech.enqueue.reset_mock()
            self.worker._docking_samples.put(DockingPadSnapshot(
                mode=2, active=True, docked_native=False, phase=5, is_aligned=True,
                orient_error=0.0, aux_metric=0.0, pad_x=0.0, pad_y=2.0, pad_z=0.0, pad_w=0.0,
                ctrl_addr=0x200000, comp_addr=0x300000,
            ))
            self.worker._poll_docking_monitor()
            spoken_dock = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
            self.assertTrue(any('31' in s or '정렬' in s for s in spoken_dock), spoken_dock)

            speech.enqueue.reset_mock()
            self.worker.dashboard_gate.commands.put('hud:docking_status')
            self.worker._poll_dashboard()
            spoken_l = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
            self.assertEqual(len(spoken_l), 1, spoken_l)
            self.assertIn('31', spoken_l[0])

    def test_docking_status_hotkey_fast_paths_docked_landed_supercruise_and_preserves_undocked_guidance(self):
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.trace import Observation
        from native.docking_bridge import DockingPadSnapshot
        from native.scaleform.models import HudTelemetrySnapshot

        self.assertTrue(self.worker.start_cycle())
        self.addCleanup(self.worker.pause)

        real_engine = AccessibilityEngine(
            expected_build_id=self.worker.install['build_id'],
            expected_session_id=self.config['session_id'],
        )
        self.worker.engine = real_engine
        self.worker.dashboard = ShipDashboard(real_engine)
        self.worker.controller = AssistiveController(real_engine, mode='product')
        speech = self.attach_mock_speech()

        fake_ui_provider = Mock(spec=UIProvider)
        fake_ui_provider.request_docking_snapshot.side_effect = AssertionError(
            'cold docking bridge scan must NOT run during fast-path states'
        )
        fake_ui_provider.request_hud_snapshot.side_effect = AssertionError(
            'blocking HUD read must NOT run during docked/landed/supercruise fast-path states'
        )
        fake_ui_provider.latest_docking_snapshot.return_value = None
        fake_ui_provider.latest_hud_snapshot.return_value = None

        orig_provider = self.worker.provider
        self.worker.provider = fake_ui_provider
        seq_counter = 1
        try:
            # 1. Docked, Landed, Supercruise -> zero blocking provider calls in KO and EN (regression for #30)
            fast_cases = [
                # Docked (bit 0) | InMainShip (bit 24)
                ((1 << 24) | (1 << 0), '현재 도킹 완료 상태입니다.', 'Currently docked.'),
                # Landed (bit 1) | InMainShip (bit 24)
                ((1 << 24) | (1 << 1), '현재 착륙 완료 상태입니다.', 'Currently landed.'),
                # Supercruise (bit 4) | InMainShip (bit 24)
                ((1 << 24) | (1 << 4), '착륙 패드 정렬 비활성', 'Landing pad alignment inactive'),
            ]
            for flags_val, expected_ko, expected_en in fast_cases:
                seq_counter += 1
                real_engine.consume(Observation(
                    self.worker.install['build_id'], self.config['session_id'],
                    seq_counter, common.now(),
                    'status', 'Status',
                    {'event': 'Status', 'timestamp': common.now(), 'Flags': flags_val, 'GuiFocus': 0},
                ))
                for lang, expected_text in (('ko', expected_ko), ('en', expected_en)):
                    with use_language(lang):
                        speech.enqueue.reset_mock()
                        self.worker.dashboard_gate.commands.put('hud:docking_status')
                        self.worker._poll_dashboard()
                        out = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
                        self.assertEqual(len(out), 1, out)
                        self.assertIn(expected_text, out[0])
            fake_ui_provider.request_docking_snapshot.assert_not_called()
            fake_ui_provider.request_hud_snapshot.assert_not_called()

            # 2. Undocked normal space, no docking granted, gear retracted -> skips cold docking bridge scan
            seq_counter += 1
            real_engine.consume(Observation(
                self.worker.install['build_id'], self.config['session_id'],
                seq_counter, common.now(),
                'status', 'Status',
                {'event': 'Status', 'timestamp': common.now(), 'Flags': (1 << 24), 'GuiFocus': 0},
            ))
            self.worker._docking_granted_active = False
            self.worker._docking_pad_live = False
            self.worker._docking_pad_number = None
            fake_ui_provider.request_hud_snapshot.side_effect = None
            fake_ui_provider.request_hud_snapshot.return_value = HudTelemetrySnapshot(validated=True)
            with use_language('ko'):
                speech.enqueue.reset_mock()
                self.worker.dashboard_gate.commands.put('hud:docking_status')
                self.worker._poll_dashboard()
                out = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
                self.assertEqual(len(out), 1, out)
                self.assertIn('착륙 패드 정렬 비활성', out[0])
            fake_ui_provider.request_docking_snapshot.assert_not_called()

            # 3. Undocked normal space with DockingGranted (TC-DOCK-02) -> live pad + HUD guidance preserved
            self.worker._docking_granted_active = True
            self.worker._docking_pad_number = 21
            active_pad = DockingPadSnapshot(
                mode=2, active=True, docked_native=False, phase=4, is_aligned=False,
                orient_error=0.0, aux_metric=0.0, pad_x=2.5, pad_y=6.0, pad_z=1.0, pad_w=0.0,
                ctrl_addr=0x200000, comp_addr=0x300000,
            )
            fake_ui_provider.request_docking_snapshot.side_effect = None
            fake_ui_provider.request_docking_snapshot.return_value = active_pad
            fake_ui_provider.request_hud_snapshot.return_value = HudTelemetrySnapshot(
                docking_info_text='Proceed to landing pad 21',
                docking_speed_text='12 m/s',
                validated=True,
            )
            for lang, expect_pad, expect_dir in (
                ('ko', '착륙 패드 21', '오른쪽 2.5'),
                ('en', 'Landing pad 21', 'Right 2.5'),
            ):
                with use_language(lang):
                    speech.enqueue.reset_mock()
                    self.worker.dashboard_gate.commands.put('hud:docking_status')
                    self.worker._poll_dashboard()
                    out = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
                    self.assertEqual(len(out), 1, out)
                    self.assertIn(expect_pad, out[0])
                    self.assertIn(expect_dir, out[0])
            self.assertEqual(fake_ui_provider.request_docking_snapshot.call_count, 2)
        finally:
            self.worker.provider = orig_provider

    def test_combat_survival_polling_and_left_alt_t_hotkey_wiring(self):
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.trace import Observation
        from native.scaleform.models import (
            CombatHudSnapshot,
            HyperspaceSystemInfo,
            SurvivalHudSnapshot,
            TargetSightSnapshot,
            ToastNotification,
            WeaponSlotSnapshot,
        )

        self.assertTrue(self.worker.start_cycle())
        self.addCleanup(self.worker.pause)

        real_engine = AccessibilityEngine(
            expected_build_id=self.worker.install['build_id'],
            expected_session_id=self.config['session_id'],
        )
        real_engine.consume(Observation(
            self.worker.install['build_id'], self.config['session_id'], self.worker.state['generation'], common.now(),
            'status', 'Status', {'event': 'Status', 'timestamp': common.now(), 'Flags': (1 << 24), 'GuiFocus': 0},
        ))
        self.worker.engine = real_engine
        self.worker.dashboard = ShipDashboard(real_engine)
        self.worker.controller = AssistiveController(real_engine, mode='product')
        speech = self.attach_mock_speech()

        combat_snap = CombatHudSnapshot(
            hardpoints=(
                WeaponSlotSnapshot(
                    name='Burst Laser',
                    side='lhs',
                    is_utility=False,
                    status_code=6,
                    status_name='STATUS_OUTOFRANGE',
                    status_text='OUT OF RANGE',
                    blocked_by_ui_mode=False,
                    analysis_mode=False,
                    tracking=False,
                ),
            ),
            analysis_mode=False,
            target_sights=TargetSightSnapshot(missile_locked=True),
            validated=True,
        )
        survival_snap = SurvivalHudSnapshot(
            interdiction_active=True,
            interdiction_escape_progress=0.75,
            interdiction_tether_progress=0.30,
            notifications=(
                ToastNotification(
                    label='Mission Update',
                    description='Target spotted',
                    colour=0,
                    colour_name='ORANGE',
                    show_legal_icon=False,
                ),
            ),
            hyperspace_info=HyperspaceSystemInfo(
                destination_system='Dromi',
                region_name='Inner Orion Spur',
                stats=('Anarchy', 'Independent'),
            ),
            validated=True,
        )

        with use_language('ko'):
            self.worker._on_combat_survival_sample(combat_snap, survival_snap)
            self.worker._poll_combat_survival_monitor()
            spoken = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
            self.assertTrue(any('Burst Laser' in s and '사거리' in s for s in spoken), spoken)
            self.assertTrue(any('탈출 우세' in s for s in spoken), spoken)
            self.assertTrue(any('Dromi' in s and 'Anarchy' in s for s in spoken), spoken)

            speech.enqueue.reset_mock()
            self.worker.dashboard_gate.commands.put('hud:combat_status')
            self.worker._poll_dashboard()
            spoken_t = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
            self.assertEqual(len(spoken_t), 1, spoken_t)
            self.assertTrue('전투' in spoken_t[0] or '표적' in spoken_t[0], spoken_t)

            # Regression for #33: Left Alt + T across all 3 undocked states when Scaleform
            # legalPlate has placeholder "..." and combat_snap is None or populated (KO & EN).
            from native.scaleform.models import HudTelemetrySnapshot
            placeholder_hud = HudTelemetrySnapshot(legal_plate_text='...', validated=True)
            fake_ui_provider = Mock(spec=UIProvider)
            fake_ui_provider.request_combat_snapshot.return_value = None
            fake_ui_provider.latest_combat_snapshot.return_value = None
            fake_ui_provider.request_hud_snapshot.return_value = placeholder_hud
            fake_ui_provider.latest_hud_snapshot.return_value = placeholder_hud
            orig_provider = self.worker.provider
            self.worker.provider = fake_ui_provider
            try:
                cases = [
                    # Combat + Hardpoints Deployed
                    ((1 << 24) | (1 << 6), '전투 모드', '하드포인트 전개', 'Combat mode', 'Hardpoints deployed'),
                    # Analysis + Hardpoints Deployed
                    ((1 << 27) | (1 << 24) | (1 << 6), '분석 모드', '하드포인트 전개', 'Analysis mode', 'Hardpoints deployed'),
                    # Analysis + Hardpoints Retracted
                    ((1 << 27) | (1 << 24), '분석 모드', '하드포인트 수납', 'Analysis mode', 'Hardpoints retracted'),
                ]
                for seq_idx, (flags_val, ko_mode, ko_hp, en_mode, en_hp) in enumerate(cases, start=2):
                    real_engine.consume(Observation(
                        self.worker.install['build_id'], self.config['session_id'],
                        seq_idx, common.now(),
                        'status', 'Status',
                        {'event': 'Status', 'timestamp': common.now(), 'Flags': flags_val, 'FireGroup': 0, 'GuiFocus': 0},
                    ))
                    for lang, exp_target, exp_mode, exp_hp in (
                        ('ko', '선택된 표적 없음', ko_mode, ko_hp),
                        ('en', 'No target selected', en_mode, en_hp),
                    ):
                        with use_language(lang):
                            speech.enqueue.reset_mock()
                            self.worker.dashboard_gate.commands.put('hud:combat_status')
                            self.worker._poll_dashboard()
                            out = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
                            self.assertEqual(len(out), 1, out)
                            self.assertNotIn('...', out[0])
                            self.assertIn(exp_target, out[0])
                            self.assertIn(exp_mode, out[0])
                            self.assertIn(exp_hp, out[0])
            finally:
                self.worker.provider = orig_provider

            # Verify _poll_ship_computer_monitor runs cleanly with foreground check & proximity alert
            from types import SimpleNamespace
            speech.enqueue.reset_mock()
            self.worker._proximity_audio_enabled = False
            self.worker._ship_computer_samples.put(SimpleNamespace(
                log_entries=(),
                log_last_index=None,
                middle_text=None,
                right_text=None,
                alarm_text=None,
                flight_alarm_text=None,
                generic_message=None,
                danger_visible=False,
                alarm_active=False,
                flight_alarm_active=False,
                missile_alarm_state=0,
                proximity_alarm_state=1,
                navigation_alarm_state=0,
                life_support_visible=False,
                life_support_text=None,
                objectives=(),
                headlocked_text=None,
                tutorial_checklist=(),
                tutorial_control_info=None,
            ))
            with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                self.worker._poll_ship_computer_monitor()
            spoken_sc = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
            self.assertTrue(any('근접' in s for s in spoken_sc), spoken_sc)

    def test_died_and_resurrect_journal_events_reset_flags_advisors_and_queues(self):
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.official_data import OfficialOrigin, OfficialSample

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                self.assertTrue(self.worker.start_cycle())
                real_engine = AccessibilityEngine(
                    expected_build_id=self.worker.install['build_id'],
                    expected_session_id=self.config['session_id'],
                )
                run_id = 'a' * 32
                real_engine.bind_official_reader('journal', run_id)
                self.worker.engine = real_engine
                self.worker.controller = AssistiveController(real_engine, mode='product')
                self.worker.dashboard = ShipDashboard(real_engine)
                self.worker.proximity_beacon = Mock()
                self.worker.proximity_beacon.status.return_value = {'enabled': False}
                self.worker.obstacle_advisor = Mock()
                self.worker.star_avoidance = Mock()
                self.worker.star_avoidance.is_obscured_armed.return_value = False

                rev = {'n': 0}

                def _make_sample(payload):
                    rev['n'] += 1
                    raw = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
                    sha = hashlib.sha256(raw).hexdigest()
                    origin = OfficialOrigin(
                        source='journal', reader_run_id=run_id, path='C:\\fake\\Journal.log',
                        device_id='0x1', file_id='0x2', identity_method='os.fstat.st_dev_st_ino',
                        continuity_epoch=1, continuity_reason='initial',
                        start_offset=0, end_offset=len(raw),
                        raw_sha256=sha, canonical_payload_sha256=sha,
                        read_started_monotonic_ns=rev['n'] * 100,
                        read_completed_monotonic_ns=rev['n'] * 100 + 10,
                        read_completed_at=payload['timestamp'], revision=rev['n'],
                    )
                    return OfficialSample(payload, origin)

                pending = []

                class _FakeJournalReader:
                    reader_run_id = run_id

                    def poll_samples(self, **_kw):
                        out = list(pending)
                        pending.clear()
                        return out

                    def drain_diagnostics(self):
                        return []

                self.worker.readers = [('journal', _FakeJournalReader())]

                # Seed active pre-death state, advisors, and queued collision/radar samples.
                self.worker._ship_destroyed = False
                self.worker._docking_computer_active = True
                self.worker._star_blocks_forward_path = True
                self.worker._collision_samples.put(object())
                self.worker._radar_samples.put(object())

                pending.append(_make_sample({'timestamp': common.now(), 'event': 'Died'}))
                with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                    self.worker.poll()

                self.assertTrue(self.worker._ship_destroyed)
                self.assertFalse(self.worker._docking_computer_active)
                self.assertFalse(self.worker._star_blocks_forward_path)
                self.assertTrue(self.worker._collision_samples.empty())
                self.assertTrue(self.worker._radar_samples.empty())
                self.worker.obstacle_advisor.reset.assert_called_once()
                self.worker.star_avoidance.reset.assert_called_once()
                self.worker.proximity_beacon.update_proximity.assert_any_call(
                    0, impact=False, suppressed=True,
                )

                # Replay Resurrect -> clears _ship_destroyed and resets advisors/queues again.
                self.worker._docking_computer_active = True
                self.worker._star_blocks_forward_path = True
                self.worker._collision_samples.put(object())
                self.worker._radar_samples.put(object())
                pending.append(_make_sample({
                    'timestamp': common.now(), 'event': 'Resurrect', 'Option': 'rebuy', 'Cost': 0,
                }))
                with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                    self.worker.poll()

                self.assertFalse(self.worker._ship_destroyed)
                self.assertFalse(self.worker._docking_computer_active)
                self.assertFalse(self.worker._star_blocks_forward_path)
                self.assertTrue(self.worker._collision_samples.empty())
                self.assertTrue(self.worker._radar_samples.empty())
                self.assertEqual(self.worker.obstacle_advisor.reset.call_count, 2)
                self.assertEqual(self.worker.star_avoidance.reset.call_count, 2)

                # Location also clears _ship_destroyed / _star_blocks_forward_path cleanly.
                self.worker._ship_destroyed = True
                self.worker._star_blocks_forward_path = True
                pending.append(_make_sample({
                    'timestamp': common.now(), 'event': 'Location', 'StarSystem': 'Dromi',
                }))
                with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                    self.worker.poll()

                self.assertFalse(self.worker._ship_destroyed)
                self.assertFalse(self.worker._star_blocks_forward_path)
                self.assertTrue(self.worker.pause())

    def test_died_resurrect_loadgame_reset_post_jump_avoidance_and_drain_queues_ko_en(self):
        from types import SimpleNamespace
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.compass_align_assist import CompassAlignAssist
        from elite_access.official_data import OfficialOrigin, OfficialSample
        from elite_access.post_jump_avoidance import PostJumpAvoidanceAssist

        class _NullReader:
            def read_focus(self, context, *, gui_focus=None, should_abort=None):
                return None

            def read_compass(self, context):
                return None

            def close(self):
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                ui_provider = UIProvider(
                    self.root,
                    host_check=self.worker.acquisition_host_check,
                    _reader_factory=lambda _p: _NullReader(),
                )
                orig_provider_factory = self.worker.provider_factory
                self.worker.provider_factory = lambda _p=ui_provider: _p
                self.assertTrue(self.worker.start_cycle())
                orig_pja = self.worker.post_jump_avoidance
                orig_ca = self.worker.compass_align
                try:
                    real_engine = AccessibilityEngine(
                        expected_build_id=self.worker.install['build_id'],
                        expected_session_id=self.config['session_id'],
                    )
                    run_id = 'a' * 32
                    real_engine.bind_official_reader('journal', run_id)
                    self.worker.engine = real_engine
                    self.worker.controller = AssistiveController(real_engine, mode='product')
                    self.worker.dashboard = ShipDashboard(real_engine)
                    self.worker._proximity_audio_enabled = False
                    speech = self.attach_mock_speech()

                    rev = {'n': 0}

                    def _make_sample(payload):
                        rev['n'] += 1
                        raw = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
                        sha = hashlib.sha256(raw).hexdigest()
                        origin = OfficialOrigin(
                            source='journal', reader_run_id=run_id, path='C:\\fake\\Journal.log',
                            device_id='0x1', file_id='0x2', identity_method='os.fstat.st_dev_st_ino',
                            continuity_epoch=1, continuity_reason='initial',
                            start_offset=0, end_offset=len(raw),
                            raw_sha256=sha, canonical_payload_sha256=sha,
                            read_started_monotonic_ns=rev['n'] * 100,
                            read_completed_monotonic_ns=rev['n'] * 100 + 10,
                            read_completed_at=payload['timestamp'], revision=rev['n'],
                        )
                        return OfficialSample(payload, origin)

                    pending = []

                    class _FakeJournalReader:
                        reader_run_id = run_id

                        def poll_samples(self, **_kw):
                            out = list(pending)
                            pending.clear()
                            return out

                        def drain_diagnostics(self):
                            return []

                    self.worker.readers = [('journal', _FakeJournalReader())]

                    pja_sent = []
                    ca_sent = []
                    clk_s = [200.0]

                    def _pja_sender(k, m, d):
                        pja_sent.append((k, m, d))
                        clk_s[0] += d
                        return True

                    def _ca_sender(k, m, d):
                        ca_sent.append((k, m, d))
                        clk_s[0] += d
                        return True

                    pja = PostJumpAvoidanceAssist(
                        key_sender=_pja_sender,
                        on_complete=self.worker._on_post_jump_complete,
                        on_abort=self.worker._on_post_jump_abort,
                        enabled=True,
                        clock_ns=lambda: int(clk_s[0] * 1_000_000_000),
                    )
                    pja._ensure_thread_locked = lambda: None
                    ca = CompassAlignAssist(
                        key_sender=_ca_sender,
                        on_escape_aligned=self.worker._on_escape_aligned,
                        clock_ns=lambda: int(clk_s[0] * 1_000_000_000),
                    )
                    ca._ensure_thread_locked = lambda: None
                    self.worker.post_jump_avoidance = pja
                    self.worker.compass_align = ca

                    for ev_payload in (
                        {'timestamp': common.now(), 'event': 'Died'},
                        {'timestamp': common.now(), 'event': 'Resurrect', 'Option': 'rebuy', 'Cost': 0},
                        {'timestamp': common.now(), 'event': 'LoadGame', 'Ship': 'SideWinder'},
                    ):
                        with self.subTest(event=ev_payload['event']):
                            clk_s[0] += 10.0
                            pja.update_context(supercruise=True, docked=False, gui_focus=0, foreground=True)
                            pja.on_hyperspace_start(star_class='DA')
                            self.assertTrue(pja.on_hyperspace_arrival())
                            self.assertEqual(pja.step_once()[0], 'stop_speed')
                            clk_s[0] += 0.30
                            self.assertEqual(pja.step_once()[0], 'pitch_up')
                            self.assertTrue(pja.active)

                            ca.update_context(docked=False, gui_focus=0, dashboard_open=False, foreground=True)
                            ca.set_escape_vector_mode(True)
                            ca.update_compass(SimpleNamespace(
                                active=True, in_front=True, off_axis_deg=20.0, azimuth_deg=20.0, elevation_deg=0.0,
                            ))
                            self.worker._escape_align_active = True
                            self.worker._escape_align_is_jump = True
                            self.worker._escape_probe_active = True
                            self.worker._seamless_beacon_auto_active = False
                            ui_provider.set_compass_streaming(True, callback=self.worker._on_compass_sample)
                            self.assertTrue(ui_provider._compass_streaming)

                            # Seed pending callback queues just before Died/Resurrect/LoadGame.
                            self.worker._post_jump_complete_queue.put('seamless_ready')
                            self.worker._post_jump_abort_queue.put(('timeout', {'phase': 'pitch_away'}))
                            self.worker._escape_aligned_queue.put(True)
                            speech.enqueue.reset_mock()
                            pja_before = len(pja_sent)
                            ca_before = len(ca_sent)

                            pending.append(_make_sample(ev_payload))
                            with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                                self.worker.poll()

                            self.assertFalse(pja.active)
                            self.assertEqual(pja.status()['phase'], 'idle')
                            self.assertFalse(ca.status()['escape_vector_mode'])
                            self.assertFalse(self.worker._escape_align_active)
                            self.assertFalse(self.worker._escape_align_is_jump)
                            self.assertFalse(self.worker._escape_probe_active)
                            self.assertFalse(ui_provider._compass_streaming)
                            self.assertTrue(self.worker._post_jump_complete_queue.empty())
                            self.assertTrue(self.worker._post_jump_abort_queue.empty())
                            self.assertTrue(self.worker._escape_aligned_queue.empty())

                            # Subsequent step_once() must emit zero keys and zero stale speech.
                            self.assertIsNone(pja.step_once())
                            self.assertIsNone(ca.step_once())
                            self.assertEqual(len(pja_sent), pja_before)
                            self.assertEqual(len(ca_sent), ca_before)
                            delivered_msgs = [m for call in speech.enqueue.call_args_list for m in call.args[0]]
                            delivered_keys = [m.key for m in delivered_msgs]
                            delivered_texts = [m.text for m in delivered_msgs]
                            for msg_key in delivered_keys:
                                self.assertFalse(msg_key.startswith('flight:post_jump_avoidance_'), delivered_keys)
                                self.assertNotEqual(msg_key, 'flight:escape_vector_aligned', delivered_keys)
                            for forbidden in (
                                '감속 완료', 'Dethrottled', '3D 비콘 활성', '3D beacon active',
                                '정렬 완료', 'aligned', '시간 초과', 'timed out',
                            ):
                                self.assertFalse(any(forbidden in txt for txt in delivered_texts), delivered_texts)
                finally:
                    pja.close()
                    ca.close()
                    self.worker.post_jump_avoidance = orig_pja
                    self.worker.compass_align = orig_ca
                    self.worker.provider_factory = orig_provider_factory
                    self.assertTrue(self.worker.pause())

    def test_sync_dashboard_context_memoizes_and_invalidates_on_star_block_or_destroyed(self):
        from elite_access.accessibility import AccessibilityEngine

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                self.assertTrue(self.worker.start_cycle())
                real_engine = AccessibilityEngine(
                    expected_build_id=self.worker.install['build_id'],
                    expected_session_id=self.config['session_id'],
                )
                self.worker.engine = real_engine
                self.worker._last_dashboard_sync_key = None
                orig_read = real_engine.read_state
                orig_resolve = self.worker._resolve_toggle_binding
                orig_configure = self.worker.dashboard_gate.configure
                counts = {'read': 0, 'resolve': 0, 'configure': 0}

                def _count_read(*a, **kw):
                    counts['read'] += 1
                    return orig_read(*a, **kw)

                def _count_resolve(*a, **kw):
                    counts['resolve'] += 1
                    return orig_resolve(*a, **kw)

                def _count_configure(*a, **kw):
                    counts['configure'] += 1
                    return orig_configure(*a, **kw)

                with patch.object(real_engine, 'read_state', side_effect=_count_read), \
                        patch.object(self.worker, '_resolve_toggle_binding', side_effect=_count_resolve), \
                        patch.object(self.worker.dashboard_gate, 'configure', side_effect=_count_configure), \
                        patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                    self.worker._sync_dashboard_context()
                    first_counts = dict(counts)
                    self.assertGreater(first_counts['read'], 0)
                    self.assertEqual(first_counts['resolve'], 1)
                    self.assertEqual(first_counts['configure'], 1)

                    # Consecutive unchanged calls hit fast-return without redundant rebuilds.
                    self.worker._sync_dashboard_context()
                    self.worker._sync_dashboard_context()
                    self.assertEqual(counts, first_counts)

                    # Changing _star_blocks_forward_path busts the key and re-syncs once.
                    self.worker._star_blocks_forward_path = True
                    self.worker._sync_dashboard_context()
                    after_star = dict(counts)
                    self.assertEqual(after_star['resolve'], 2)
                    self.assertEqual(after_star['configure'], 2)
                    self.worker._sync_dashboard_context()
                    self.assertEqual(counts, after_star)

                    # Changing _ship_destroyed busts the key and re-syncs once.
                    self.worker._ship_destroyed = True
                    self.worker._sync_dashboard_context()
                    after_dead = dict(counts)
                    self.assertEqual(after_dead['resolve'], 3)
                    self.assertEqual(after_dead['configure'], 3)
                    self.worker._sync_dashboard_context()
                    self.assertEqual(counts, after_dead)
                self.assertTrue(self.worker.pause())

    def test_sync_dashboard_context_invalidates_on_proximity_impact_and_star_obscured_under_unchanged_rev_ko_en(self):
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.ui import UIProvider

        class _StubUIProvider(UIProvider):
            def __init__(self):
                self._compass_streaming = False
                self.hud_calls = []
                self.radar_calls = []

            def in_text_input(self):
                return False

            def set_gui_focus(self, *a, **kw):
                pass

            def set_hud_monitoring(self, enabled, *, callback=None, interval_s=1.25, topic='distance'):
                self.hud_calls.append((enabled, topic, interval_s))

            def set_ship_computer_monitoring(self, *a, **kw):
                pass

            def set_orbital_monitoring(self, *a, **kw):
                pass

            def set_docking_monitoring(self, *a, **kw):
                pass

            def set_combat_survival_monitoring(self, *a, **kw):
                pass

            def set_collision_monitoring(self, *a, **kw):
                pass

            def set_radar_monitoring(self, enabled, *, callback=None, interval_s=0.35):
                self.radar_calls.append((enabled, interval_s))

            def latest_compass_snapshot(self, *, max_age_s=1.5):
                return None

            def latest_hud_snapshot(self, *, topic='all', max_age_s=2.5):
                return None

            def stop(self):
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='stub')

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                self.assertTrue(self.worker.start_cycle())
                orig_provider = self.worker.provider
                try:
                    real_engine = AccessibilityEngine(
                        expected_build_id=self.worker.install['build_id'],
                        expected_session_id=self.config['session_id'],
                    )
                    real_engine.consume(Observation(
                        self.worker.install['build_id'], self.config['session_id'], 1, common.now(),
                        'status', 'Status', {'event': 'Status', 'timestamp': common.now(), 'Flags': (1 << 24), 'GuiFocus': 0},
                    ))
                    self.worker.engine = real_engine
                    stub_provider = _StubUIProvider()
                    self.worker.provider = stub_provider
                    self.worker._last_dashboard_sync_key = None

                    prox_flag = {'prox': False, 'impact': False}
                    star_flag = {'armed': False}
                    boost_calls = []
                    orig_boost = self.worker.dashboard_gate.configure_boost_guard

                    def _track_boost(**kw):
                        boost_calls.append(dict(kw))
                        return orig_boost(**kw)

                    rev_before = real_engine.catalog_revision
                    with patch.object(self.worker.ship_computer_monitor, 'proximity_active', side_effect=lambda: prox_flag['prox']), \
                            patch.object(self.worker.ship_computer_monitor, 'recent_impact', side_effect=lambda: prox_flag['impact']), \
                            patch.object(self.worker.star_avoidance, 'is_obscured_armed', side_effect=lambda: star_flag['armed']), \
                            patch.object(self.worker.dashboard_gate, 'configure_boost_guard', side_effect=_track_boost), \
                            patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                        # 1. Initial sync -> normal cruise distance HUD + 0.40s radar + inactive boost guard.
                        self.worker._sync_dashboard_context()
                        self.assertEqual(len(boost_calls), 1)
                        self.assertFalse(boost_calls[-1]['active'])
                        self.assertIsNone(boost_calls[-1]['reason'])
                        self.assertEqual(stub_provider.hud_calls[-1], (True, 'distance', 1.25))
                        self.assertEqual(stub_provider.radar_calls[-1], (True, 0.40))

                        # Unchanged state hits fast-return.
                        self.worker._sync_dashboard_context()
                        self.assertEqual(len(boost_calls), 1)

                        # 2. Scaleform proximity_active -> True (rev unchanged!) busts key, arms boost guard & 0.75s summary HUD.
                        prox_flag['prox'] = True
                        self.worker._sync_dashboard_context()
                        self.assertEqual(real_engine.catalog_revision, rev_before)
                        self.assertEqual(len(boost_calls), 2)
                        self.assertTrue(boost_calls[-1]['active'])
                        self.assertEqual(boost_calls[-1]['reason'], 'proximity')
                        self.assertEqual(stub_provider.hud_calls[-1], (True, 'summary', 0.75))

                        # 3. Proximity clears (rev unchanged!) -> disarms boost guard & restores distance HUD.
                        prox_flag['prox'] = False
                        self.worker._sync_dashboard_context()
                        self.assertEqual(len(boost_calls), 3)
                        self.assertFalse(boost_calls[-1]['active'])
                        self.assertIsNone(boost_calls[-1]['reason'])
                        self.assertEqual(stub_provider.hud_calls[-1], (True, 'distance', 1.25))

                        # 4. recent_impact -> True alone (rev unchanged!) also busts key & arms boost guard.
                        prox_flag['impact'] = True
                        self.worker._sync_dashboard_context()
                        self.assertEqual(len(boost_calls), 4)
                        self.assertTrue(boost_calls[-1]['active'])
                        self.assertEqual(boost_calls[-1]['reason'], 'proximity')
                        prox_flag['impact'] = False
                        self.worker._sync_dashboard_context()
                        self.assertEqual(len(boost_calls), 5)
                        self.assertFalse(boost_calls[-1]['active'])

                        # 5. star_avoidance.is_obscured_armed -> True (rev unchanged!) busts key & speeds radar to 0.22s.
                        star_flag['armed'] = True
                        self.worker._sync_dashboard_context()
                        self.assertEqual(real_engine.catalog_revision, rev_before)
                        self.assertEqual(stub_provider.radar_calls[-1], (True, 0.22))

                        # Disarming restores 0.40s radar, and subsequent unchanged tick hits fast-return.
                        star_flag['armed'] = False
                        self.worker._sync_dashboard_context()
                        self.assertEqual(stub_provider.radar_calls[-1], (True, 0.40))
                        calls_after = len(boost_calls)
                        self.worker._sync_dashboard_context()
                        self.assertEqual(len(boost_calls), calls_after)
                finally:
                    self.worker.provider = orig_provider
                    self.assertTrue(self.worker.pause())

    def test_solo_play_docked_load_suppresses_spurious_impact_until_undocked_flight_ko_en(self):
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.assistive_controls import AssistiveController
        from elite_access.official_data import OfficialOrigin, OfficialSample

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                self.assertTrue(self.worker.start_cycle())
                try:
                    clock = [datetime.now(timezone.utc) - timedelta(seconds=1.5)]
                    real_engine = AccessibilityEngine(
                        expected_build_id=self.worker.install['build_id'],
                        expected_session_id=self.config['session_id'],
                    )
                    self.worker.engine = real_engine
                    self.worker.controller = AssistiveController(real_engine, mode='product')
                    self.worker._proximity_audio_enabled = False
                    speech = self.attach_mock_speech()

                    def _step_ts(seconds: float = 0.2) -> str:
                        clock[0] = clock[0] + timedelta(seconds=seconds)
                        return clock[0].isoformat().replace('+00:00', 'Z')

                    def _make_sample(source: str, payload: dict, rev: int) -> OfficialSample:
                        raw = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
                        sha = hashlib.sha256(raw).hexdigest()
                        origin = OfficialOrigin(
                            source=source,
                            reader_run_id='1' * 32,
                            path=f'C:\\fake\\{source}.json',
                            device_id='0x1',
                            file_id='0x2',
                            identity_method='os.fstat.st_dev_st_ino',
                            continuity_epoch=1,
                            continuity_reason='initial',
                            start_offset=0,
                            end_offset=len(raw),
                            raw_sha256=sha,
                            canonical_payload_sha256=sha,
                            read_started_monotonic_ns=rev * 100,
                            read_completed_monotonic_ns=rev * 100 + 10,
                            read_completed_at=payload['timestamp'],
                            revision=rev,
                        )
                        return OfficialSample(payload, origin)

                    real_engine.bind_official_reader('journal', '1' * 32)
                    real_engine.bind_official_reader('status', '1' * 32)
                    j_rev = 0
                    s_rev = 0

                    def _feed_journal(payload: dict):
                        nonlocal j_rev
                        j_rev += 1
                        sample = _make_sample('journal', payload, j_rev)
                        buf = [sample]

                        class _JReader:
                            reader_run_id = '1' * 32

                            def poll_samples(self, **_kw):
                                out = list(buf)
                                buf.clear()
                                return out

                            def drain_diagnostics(self):
                                return []

                        self.worker.readers = [('journal', _JReader())]
                        with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                            self.worker.poll()
                        self.assertIsNone(real_engine.last_rejection, payload)

                    def _feed_status(flags: int, gui_focus: int = 0):
                        nonlocal s_rev
                        s_rev += 1
                        payload = {'event': 'Status', 'timestamp': _step_ts(), 'Flags': flags, 'GuiFocus': gui_focus}
                        sample = _make_sample('status', payload, s_rev)
                        buf = [sample]

                        class _SReader:
                            reader_run_id = '1' * 32

                            def poll_samples(self, **_kw):
                                out = list(buf)
                                buf.clear()
                                return out

                            def drain_diagnostics(self):
                                return []

                        self.worker.readers = [('status', _SReader())]
                        with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                            self.worker.poll()
                        self.assertIsNone(real_engine.last_rejection, payload)

                    def _sc_snap(alarm_text: str | None = None, *, danger: bool = False):
                        return SimpleNamespace(
                            log_last_index=0,
                            new_log_entries=(),
                            middle_notification=None,
                            right_notification=None,
                            alarm_text=alarm_text,
                            flight_alarm_text=None,
                            generic_message=None,
                            danger_visible=danger,
                            alarm_active=bool(alarm_text),
                            flight_alarm_active=False,
                            missile_alarm_state=0,
                            proximity_alarm_state=0,
                            navigation_alarm_state=0,
                            life_support_visible=False,
                            life_support_time=None,
                            life_support_label=None,
                            objectives=(),
                            headlocked_text=None,
                            tutorial_checklist=(),
                            tutorial_control_info=None,
                        )

                    # 1. LoadGame arrives (Solo Play loading, before Location/Status settle) -> spurious Impact suppressed.
                    _feed_journal({'event': 'LoadGame', 'timestamp': _step_ts(), 'Ship': 'SideWinder'})
                    self.assertTrue(self.worker._awaiting_cockpit_location)
                    speech.enqueue.reset_mock()
                    self.worker._ship_computer_samples.put(_sc_snap('Impact', danger=True))
                    with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                        self.worker._poll_ship_computer_monitor()
                    spoken_loading = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
                    self.assertEqual(spoken_loading, [])

                    # 2. Location (Docked=True) + docked Status -> Impact remains suppressed while docked.
                    _feed_journal({
                        'event': 'Location', 'timestamp': _step_ts(),
                        'Docked': True, 'StarSystem': 'Dromi', 'StationName': 'Mawson Dock',
                    })
                    self.assertFalse(self.worker._awaiting_cockpit_location)
                    _feed_status((1 << 24) | 1, gui_focus=0)
                    speech.enqueue.reset_mock()
                    self.worker._ship_computer_samples.put(_sc_snap(None))
                    self.worker._ship_computer_samples.put(_sc_snap('Impact', danger=True))
                    with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                        self.worker._poll_ship_computer_monitor()
                    spoken_docked = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
                    self.assertEqual(spoken_docked, [])

                    # 3. Undocked in flight -> real IMPACT speaks immediately.
                    _feed_journal({'event': 'Undocked', 'timestamp': _step_ts(), 'StationName': 'Mawson Dock'})
                    _feed_status(1 << 24, gui_focus=0)
                    self.assertEqual(real_engine.read_state('context.vehicle').value, 'ship')
                    self.assertIs(real_engine.read_state('vehicle.docked').value, False)
                    speech.enqueue.reset_mock()
                    self.worker._ship_computer_samples.put(_sc_snap(None))
                    self.worker._ship_computer_samples.put(_sc_snap('IMPACT', danger=True))
                    with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                        self.worker._poll_ship_computer_monitor()
                    spoken_flight = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
                    self.assertEqual(spoken_flight, ['IMPACT'])
                finally:
                    self.assertTrue(self.worker.pause())

    def test_loadgame_clears_stale_docking_clearance_boost_guard_and_tactical_state_ko_en(self):
        import hashlib
        import json
        from types import SimpleNamespace
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.assistive_controls import AssistiveController
        from elite_access.official_data import OfficialOrigin, OfficialSample

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                self.assertTrue(self.worker.start_cycle())
                orig_docking_beacon = self.worker.docking_beacon
                try:
                    now = [datetime.now(timezone.utc) - timedelta(seconds=2.5)]
                    real_engine = AccessibilityEngine(
                        expected_build_id=self.worker.install['build_id'],
                        expected_session_id=self.config['session_id'],
                    )
                    real_engine.bind_official_reader('journal', '1' * 32)
                    real_engine.bind_official_reader('status', '1' * 32)
                    self.worker.engine = real_engine
                    self.worker.controller = AssistiveController(real_engine, mode='product')
                    self.worker._proximity_audio_enabled = False
                    speech = self.attach_mock_speech()
                    docking_beacon = Mock()
                    docking_beacon.status.return_value = {'enabled': False}
                    self.worker.docking_beacon = docking_beacon

                    j_rev = 0
                    s_rev = 0

                    def _step_ts():
                        now[0] = now[0] + timedelta(seconds=0.2)
                        return now[0].isoformat().replace('+00:00', 'Z')

                    def _feed(source: str, payload: dict):
                        nonlocal j_rev, s_rev
                        if source == 'journal':
                            j_rev += 1
                            rev = j_rev
                        else:
                            s_rev += 1
                            rev = s_rev
                        raw = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
                        sha = hashlib.sha256(raw).hexdigest()
                        origin = OfficialOrigin(
                            source=source,
                            reader_run_id='1' * 32,
                            path=f'C:\\fake\\{source}.json',
                            device_id='0x1',
                            file_id='0x2',
                            identity_method='os.fstat.st_dev_st_ino',
                            continuity_epoch=1,
                            continuity_reason='initial',
                            start_offset=0,
                            end_offset=len(raw),
                            raw_sha256=sha,
                            canonical_payload_sha256=sha,
                            read_started_monotonic_ns=rev * 100,
                            read_completed_monotonic_ns=rev * 100 + 10,
                            read_completed_at=payload['timestamp'],
                            revision=rev,
                        )
                        sample = OfficialSample(payload, origin)
                        buf = [sample]

                        class _R:
                            reader_run_id = '1' * 32

                            def poll_samples(self, **_kw):
                                out = list(buf)
                                buf.clear()
                                return out

                            def drain_diagnostics(self):
                                return []

                        self.worker.readers = [(source, _R())]
                        with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                            self.worker.poll()
                        self.assertIsNone(real_engine.last_rejection, payload)

                    # 1. Previous session gets DockingGranted(Pad 31), DockingComputer music, hyperspace, & docking boost guard
                    _feed('journal', {'event': 'DockingGranted', 'timestamp': _step_ts(), 'LandingPad': 31, 'StationName': 'Mawson Dock'})
                    _feed('journal', {'event': 'Music', 'timestamp': _step_ts(), 'MusicTrack': 'DockingComputer'})
                    _feed('journal', {'event': 'StartJump', 'timestamp': _step_ts(), 'JumpType': 'Hyperspace', 'StarSystem': 'Sol', 'StarClass': 'G'})
                    _feed('status', {'event': 'Status', 'timestamp': _step_ts(), 'Flags': 1 << 24, 'GuiFocus': 0})
                    self.assertTrue(self.worker._docking_granted_active)
                    self.assertEqual(self.worker._docking_pad_number, 31)
                    self.assertTrue(self.worker._docking_computer_active)
                    self.assertTrue(self.worker._hyperspace_jump_in_progress)
                    self.worker.dashboard_gate.configure_boost_guard(enabled=True, active=True, reason='docking', boost_vk=0x09)
                    self.worker._docking_samples.put(SimpleNamespace(active=True, pad_local=(1.0, 2.0, 3.0)))

                    # 2. LoadGame -> Location(Docked=True) -> Undocked MUST clear all prior session latches
                    _feed('journal', {'event': 'LoadGame', 'timestamp': _step_ts(), 'Ship': 'SideWinder'})
                    self.assertTrue(self.worker._awaiting_cockpit_location)
                    self.assertFalse(self.worker._docking_granted_active)
                    self.assertIsNone(self.worker._docking_pad_number)
                    self.assertFalse(self.worker._docking_pad_live)
                    self.assertFalse(self.worker._docking_computer_active)
                    self.assertFalse(self.worker._hyperspace_jump_in_progress)
                    self.assertTrue(self.worker._docking_samples.empty())
                    self.assertNotEqual(self.worker.dashboard_gate.status().get('boost_guard_reason'), 'docking')
                    docking_beacon.set_enabled.assert_called_with(False)

                    _feed('journal', {'event': 'Location', 'timestamp': _step_ts(), 'Docked': True, 'StarSystem': 'Dromi', 'StationName': 'Mawson Dock'})
                    _feed('status', {'event': 'Status', 'timestamp': _step_ts(), 'Flags': (1 << 24) | 1, 'GuiFocus': 0})
                    _feed('journal', {'event': 'Undocked', 'timestamp': _step_ts(), 'StationName': 'Mawson Dock'})
                    _feed('status', {'event': 'Status', 'timestamp': _step_ts(), 'Flags': 1 << 24, 'GuiFocus': 0})
                    self.assertNotEqual(self.worker.dashboard_gate.status().get('boost_guard_reason'), 'docking')

                    # 3. Left Alt + L must NOT report stale pad 31, and departure pad snapshot must stay silent
                    speech.enqueue.reset_mock()
                    docking_beacon.reset_mock()
                    self.worker._handle_docking_status_hotkey()
                    spoken_hotkey = ' '.join(m.text for call in speech.enqueue.call_args_list for m in call.args[0])
                    self.assertNotIn('31', spoken_hotkey)
                    speech.enqueue.reset_mock()
                    self.worker._docking_samples.put(SimpleNamespace(
                        active=True, pad_local=(0.5, 4.0, 1.0), orient_error=0.05,
                        landing_gear_deployed=False, docking_phase=1,
                    ))
                    with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                        self.worker._poll_docking_monitor()
                    spoken_dep = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
                    self.assertEqual(spoken_dep, [])
                    docking_beacon.set_enabled.assert_not_called()
                finally:
                    self.worker.docking_beacon = orig_docking_beacon
                    self.assertTrue(self.worker.pause())

    def test_escape_align_holds_across_transient_status_invalidation_gap_ko_en(self):
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.ui import UIProvider

        for lang, align_phrase in (
            ('ko', '도약 목표 자동 정렬 중'),
            ('en', 'Auto-aligning to jump target'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                self.worker.start_cycle()
                orig_provider = self.worker.provider
                orig_deliver = self.worker.deliver
                try:
                    now = [datetime.now(timezone.utc)]
                    real_engine = AccessibilityEngine(
                        expected_build_id=self.worker.install['build_id'],
                        expected_session_id=self.config['session_id'],
                        now=lambda: now[0],
                    )
                    self.worker.engine = real_engine
                    fake_provider = Mock(spec=UIProvider)
                    fake_provider._compass_streaming = False
                    fake_provider.in_text_input.return_value = False
                    fake_provider.latest_compass_snapshot.return_value = None
                    fake_provider.latest_radar_snapshot.return_value = None
                    fake_provider.status.return_value = {'ready': False}
                    fake_provider.stop.return_value = ProviderStopProof(
                        no_attach_verified=True, recovery_required=False, detail='closed',
                    )
                    self.worker.provider = fake_provider
                    delivered: list[str] = []
                    self.worker.deliver = lambda msgs: delivered.extend(m.text for m in msgs)

                    seq = 0

                    def _push_status(flags: int, flags2: int = 0):
                        nonlocal seq
                        seq += 1
                        real_engine.consume(Observation(
                            self.worker.install['build_id'], self.config['session_id'], seq, now[0].isoformat(),
                            'status', 'Status',
                            {'event': 'Status', 'timestamp': now[0].isoformat(), 'Flags': flags, 'Flags2': flags2, 'GuiFocus': 0},
                        ))

                    with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                        # Start hyperspace FSD charging -> escape align activates and announces once.
                        _push_status((1 << 24) | (1 << 17), flags2=(1 << 19))
                        self.worker._sync_dashboard_context()
                        self.assertTrue(self.worker._escape_align_active)
                        self.assertEqual(delivered.count(align_phrase), 1)

                        # Transient Status.json invalidation must hold _escape_align_active without restarting.
                        real_engine.invalidate_official_source('status', 'invalid_status_snapshot')
                        self.worker._sync_dashboard_context()
                        self.assertTrue(self.worker._escape_align_active)

                        # Valid Status resumes 50ms later -> must NOT announce a second restart.
                        now[0] += timedelta(milliseconds=50)
                        _push_status((1 << 24) | (1 << 17), flags2=(1 << 19))
                        self.worker._sync_dashboard_context()
                        self.assertTrue(self.worker._escape_align_active)
                        self.assertEqual(delivered.count(align_phrase), 1)

                        # Real FSD charging completion turns escape align off cleanly.
                        now[0] += timedelta(seconds=1)
                        _push_status(1 << 24, flags2=0)
                        self.worker._sync_dashboard_context()
                        self.assertFalse(self.worker._escape_align_active)
                finally:
                    self.worker.deliver = orig_deliver
                    self.worker.provider = orig_provider
                    self.assertTrue(self.worker.pause())

    def test_escape_align_gap_hold_is_bounded_and_released_by_jump_transitions_ko_en(self):
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.ui import UIProvider

        charging_flags = (1 << 24) | (1 << 17)
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                self.worker.start_cycle()
                orig_provider = self.worker.provider
                orig_deliver = self.worker.deliver
                orig_post_jump = self.worker.post_jump_avoidance
                try:
                    now = [datetime.now(timezone.utc)]
                    real_engine = AccessibilityEngine(
                        expected_build_id=self.worker.install['build_id'],
                        expected_session_id=self.config['session_id'],
                        now=lambda: now[0],
                    )
                    self.worker.engine = real_engine
                    fake_provider = Mock(spec=UIProvider)
                    fake_provider._compass_streaming = False
                    fake_provider.in_text_input.return_value = False
                    fake_provider.latest_compass_snapshot.return_value = None
                    fake_provider.latest_radar_snapshot.return_value = None
                    fake_provider.status.return_value = {'ready': False}
                    fake_provider.stop.return_value = ProviderStopProof(
                        no_attach_verified=True, recovery_required=False, detail='closed',
                    )
                    self.worker.provider = fake_provider
                    self.worker.deliver = lambda msgs: None
                    post_jump = Mock()
                    post_jump.status.return_value = {}
                    post_jump.on_hyperspace_arrival.return_value = False
                    self.worker.post_jump_avoidance = post_jump
                    seq = 0

                    def _push_status(flags: int, flags2: int = 0):
                        nonlocal seq
                        seq += 1
                        real_engine.consume(Observation(
                            self.worker.install['build_id'], self.config['session_id'], seq, now[0].isoformat(),
                            'status', 'Status',
                            {'event': 'Status', 'timestamp': now[0].isoformat(), 'Flags': flags,
                             'Flags2': flags2, 'GuiFocus': 0},
                        ))

                    def _last_escape_ctx():
                        calls = [c for c in post_jump.update_context.call_args_list
                                 if 'escape_vector_active' in c.kwargs]
                        return calls[-1].kwargs['escape_vector_active'] if calls else None

                    with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                        # 1. Grace window: a gap longer than FSD_CHARGING_GAP_HOLD_S releases alignment.
                        _push_status(charging_flags, flags2=(1 << 19))
                        self.worker._sync_dashboard_context()
                        self.assertTrue(self.worker._escape_align_active)
                        real_engine.invalidate_official_source('status', 'invalid_status_snapshot')
                        self.worker._sync_dashboard_context()
                        self.assertTrue(self.worker._escape_align_active)
                        self.worker._fsd_charge_last_true_mono -= self.worker.FSD_CHARGING_GAP_HOLD_S + 0.5
                        self.worker._sync_dashboard_context()
                        self.assertFalse(self.worker._escape_align_active)
                        self.assertIs(_last_escape_ctx(), False)

                        # 2. Hyperspace StartJump releases the hold immediately (no grace wait), so
                        #    PostJumpAvoidanceAssist never sees escape_vector_active=True on arrival.
                        now[0] += timedelta(seconds=1)
                        _push_status(charging_flags, flags2=(1 << 19))
                        self.worker._sync_dashboard_context()
                        self.assertTrue(self.worker._escape_align_active)
                        self.worker._release_fsd_charge_gap_hold('StartJump')
                        self.worker._hyperspace_jump_in_progress = True
                        real_engine.invalidate_official_source('status', 'journal_context_transition:StartJump')
                        self.worker._sync_dashboard_context()
                        self.assertFalse(self.worker._escape_align_active)
                        self.assertIs(_last_escape_ctx(), False)
                        self.worker._hyperspace_jump_in_progress = False

                        # 3. Died / FSDJump also clear the charge timer entirely.
                        for ev_kind in ('FSDJump', 'Died', 'LoadGame', 'Resurrect', 'Shutdown'):
                            now[0] += timedelta(seconds=1)
                            _push_status(charging_flags, flags2=(1 << 19))
                            self.worker._sync_dashboard_context()
                            self.assertTrue(self.worker._escape_align_active, ev_kind)
                            self.worker._release_fsd_charge_gap_hold(ev_kind)
                            self.assertIsNone(self.worker._fsd_charge_started_mono, ev_kind)
                            self.assertIsNone(self.worker._fsd_charge_last_true_mono, ev_kind)
                            real_engine.invalidate_official_source('status', f'journal_context_transition:{ev_kind}')
                            self.worker._sync_dashboard_context()
                            self.assertFalse(self.worker._escape_align_active, ev_kind)
                finally:
                    self.worker.post_jump_avoidance = orig_post_jump
                    self.worker.deliver = orig_deliver
                    self.worker.provider = orig_provider
                    self.assertTrue(self.worker.pause())

    def test_exit_on_stop_writes_stop_receipt_even_when_stop_event_precedes_command_poll(self):
        self.worker._exit_on_stop = True
        self.worker.owned_handle = self.handle
        self.worker.state['game'] = self.identity
        self.worker.state['game_owned'] = True
        self.handle.probe.return_value = {
            'status': 'running', 'running': True, 'handle_verified': True, 'identity': self.identity,
        }
        cmd_id = 'e' * 32
        cmd = {
            'kind': 'stop', 'mode': 'product', 'id': cmd_id,
            'session_id': self.worker.state['session_id'], 'generation': 1,
            'created_at': common.now(),
        }

        def fake_start_cycle():
            self.worker.state.update(product_running=True, phase=product.PRODUCT_ACTIVE, generation=1)
            self.worker.publish(product.PRODUCT_ACTIVE)
            # Write the stop command file and simulate watch_stop setting worker.stop
            # BEFORE run() reaches process_commands().
            common.atomic_json(self.worker.session / 'commands' / f'{cmd_id}.json', cmd)
            self.worker.stop.set()
            return True

        with patch.object(self.worker, 'bootstrap'), \
             patch.object(self.worker, 'start_cycle', side_effect=fake_start_cycle), \
             patch.object(self.worker, 'poll'):
            self.worker.run()

        receipt_path = self.worker.session / 'receipts' / f'{cmd_id}.json'
        self.assertTrue(receipt_path.is_file(), 'Broker must write stop receipt before closing on exit_on_stop')
        receipt = common.read_json(receipt_path)
        self.assertEqual(receipt['id'], cmd_id)
        self.assertTrue(receipt['success'])
        self.assertTrue(receipt['stop_requested'])
        self.assertTrue(receipt['cleanup_complete'])
        self.assertEqual(self.worker.state['phase'], 'closed')
        self.assertEqual(self.worker.state['cleanup_state'], 'complete')

    def test_heartbeat_publish_failure_does_not_advance_timestamp_and_retries_promptly(self):
        self.worker._exit_on_stop = True
        self.worker.owned_handle = self.handle
        self.worker.state['game'] = self.identity
        self.worker.state['game_owned'] = True
        self.handle.probe.return_value = {
            'status': 'running', 'running': True, 'handle_verified': True, 'identity': self.identity,
        }
        orig_atomic = common.atomic_json
        active_path = (self.worker.project / 'runtime' / 'active.json').resolve()
        active_attempts = {'count': 0}

        def fail_once_on_active(path, value, **kwargs):
            if Path(path).resolve() == active_path:
                active_attempts['count'] += 1
                if active_attempts['count'] == 1:
                    raise PermissionError('simulated transient active.json read lock')
            return orig_atomic(path, value, **kwargs)

        prev_mono = self.worker._last_publish_mono
        with patch.object(common, 'atomic_json', side_effect=fail_once_on_active):
            ok_first = self.worker.publish(product.PRODUCT_ACTIVE, required=False)
            self.assertFalse(ok_first)
            self.assertEqual(self.worker._last_publish_mono, prev_mono)

            ok_retry = self.worker.publish(product.PRODUCT_ACTIVE, required=False)
            self.assertTrue(ok_retry)
            self.assertGreater(self.worker._last_publish_mono, prev_mono)
            self.assertEqual(self.worker._publish_retry_after_mono, 0.0)

        # Also verify run() retries a failed heartbeat within PUBLISH_RETRY_INTERVAL_S
        # rather than waiting a full HEARTBEAT_PUBLISH_INTERVAL_S.
        self.worker.HEARTBEAT_PUBLISH_INTERVAL_S = 5.0
        self.worker.PUBLISH_RETRY_INTERVAL_S = 0.02
        publish_outcomes = []
        orig_publish = self.worker.publish

        def controlled_publish(phase=None, *, required=True):
            is_active_heartbeat = (
                phase is None and required is False
                and self.worker.state.get('phase') == product.PRODUCT_ACTIVE
            )
            if is_active_heartbeat and len(publish_outcomes) == 0:
                publish_outcomes.append(False)
                return False
            res = orig_publish(phase, required=required)
            if is_active_heartbeat:
                publish_outcomes.append(res)
                self.worker.stop.set()
            return res

        def start_and_age_heartbeat():
            self.worker.state.update(product_running=True, phase=product.PRODUCT_ACTIVE, generation=1)
            orig_publish(product.PRODUCT_ACTIVE)
            # Age _last_publish_mono so the first run() iteration triggers a heartbeat immediately.
            self.worker._last_publish_mono -= 10.0
            return True

        with patch.object(self.worker, 'bootstrap'), \
             patch.object(self.worker, 'start_cycle', side_effect=start_and_age_heartbeat), \
             patch.object(self.worker, 'process_commands'), \
             patch.object(self.worker, 'poll'), \
             patch.object(self.worker, 'publish', side_effect=controlled_publish):
            started = time.monotonic()
            self.worker.run()
            elapsed = time.monotonic() - started
        self.assertEqual(publish_outcomes, [False, True])
        self.assertLess(elapsed, 2.0)

    def test_worker_docked_state_not_masked_by_invalidated_peer_journal_ko_en(self):
        from types import SimpleNamespace
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.ui import UIProvider

        class _RecordingProvider(UIProvider):
            def __init__(self):
                self._compass_streaming = False
                self.hud_calls = []
                self.sc_calls = []

            def in_text_input(self):
                return False

            def set_gui_focus(self, *a, **kw):
                pass

            def set_hud_monitoring(self, enabled, *, callback=None, interval_s=1.25, topic='distance'):
                self.hud_calls.append((enabled, topic, interval_s))

            def set_ship_computer_monitoring(self, enabled, *, callback=None, interval_s=1.0):
                self.sc_calls.append((enabled, interval_s))

            def set_orbital_monitoring(self, *a, **kw):
                pass

            def set_docking_monitoring(self, *a, **kw):
                pass

            def set_combat_survival_monitoring(self, *a, **kw):
                pass

            def set_collision_monitoring(self, *a, **kw):
                pass

            def set_radar_monitoring(self, *a, **kw):
                pass

            def latest_compass_snapshot(self, *, max_age_s=1.5):
                return None

            def latest_hud_snapshot(self, *, topic='all', max_age_s=2.5):
                return None

            def latest_radar_snapshot(self, *, max_age_s=2.5):
                return None

            def stop(self):
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='stub')

        for lang, docked_phrase in (
            ('ko', '현재 도킹 완료 상태입니다.'),
            ('en', 'Currently docked.'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                self.assertTrue(self.worker.start_cycle())
                orig_provider = self.worker.provider
                try:
                    now = [datetime(2026, 12, 8, 6, 0, 0, tzinfo=timezone.utc)]
                    real_engine = AccessibilityEngine(
                        expected_build_id=self.worker.install['build_id'],
                        expected_session_id=self.config['session_id'],
                        now=lambda: now[0],
                    )
                    self.worker.engine = real_engine
                    self.worker.controller = AssistiveController(real_engine, mode='product')
                    self.worker.dashboard = ShipDashboard(real_engine)
                    rec_provider = _RecordingProvider()
                    self.worker.provider = rec_provider
                    self.worker._last_dashboard_sync_key = None
                    self.worker._awaiting_cockpit_location = False
                    self.worker._proximity_audio_enabled = False
                    speech = self.attach_mock_speech()

                    # Record Docked in journal, then invalidate journal (journal_rotated),
                    # while Status.json continues reporting Flags = InMainShip | Docked.
                    real_engine.consume(Observation(
                        self.worker.install['build_id'], self.config['session_id'], 1, now[0].isoformat(),
                        'journal', 'Docked', {
                            'event': 'Docked', 'timestamp': now[0].isoformat(),
                            'StationName': 'Mawson Dock', 'StarSystem': 'Dromi',
                        },
                    ))
                    real_engine.invalidate_official_source('journal', 'journal_rotated')
                    real_engine.consume(Observation(
                        self.worker.install['build_id'], self.config['session_id'], 2, now[0].isoformat(),
                        'status', 'Status', {
                            'event': 'Status', 'timestamp': now[0].isoformat(),
                            'Flags': (1 << 24) | 1, 'Flags2': 0, 'GuiFocus': 0,
                        },
                    ))

                    impact_snap = SimpleNamespace(
                        log_last_index=0, new_log_entries=(), middle_notification=None,
                        right_notification=None, alarm_text='IMPACT', flight_alarm_text=None,
                        generic_message=None, danger_visible=True, alarm_active=True,
                        flight_alarm_active=False, missile_alarm_state=0, proximity_alarm_state=1,
                        navigation_alarm_state=0, life_support_visible=False, life_support_time=None,
                        life_support_label=None, objectives=(), headlocked_text=None,
                        tutorial_checklist=(), tutorial_control_info=None,
                    )

                    # Check both current status and quiet-TTL last_known status.
                    for phase, advance_s in (('current', 0), ('last_known', 12)):
                        with self.subTest(phase=phase):
                            if advance_s:
                                now[0] = now[0] + timedelta(seconds=advance_s)
                                self.worker._last_dashboard_sync_key = None
                            with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                                self.worker._sync_dashboard_context()
                            self.assertFalse(self.worker._hud_monitor_active)
                            self.assertTrue(self.worker._sc_monitor_active)
                            self.assertEqual(self.worker._sc_monitor_interval_s, 1.5)

                            speech.enqueue.reset_mock()
                            self.worker._ship_computer_samples.put(impact_snap)
                            with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                                self.worker._poll_ship_computer_monitor()
                            spoken_sc = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
                            self.assertEqual(spoken_sc, [])

                            speech.enqueue.reset_mock()
                            self.worker._handle_docking_status_hotkey()
                            spoken_dock = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
                            self.assertEqual(spoken_dock, [docked_phrase])

                    # Once status itself is invalidated, docked_now clears cleanly.
                    real_engine.invalidate_official_source('status', 'invalid_status_snapshot')
                    self.worker._last_dashboard_sync_key = None
                    with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                        self.worker._sync_dashboard_context()
                    self.assertTrue(self.worker._hud_monitor_active)
                    self.assertEqual(self.worker._sc_monitor_interval_s, 0.9)
                finally:
                    self.worker.provider = orig_provider
                    self.assertTrue(self.worker.pause())

    def test_importing_runtime_and_hotkeys_defers_native_scaleform_ko_en(self):
        import os
        import subprocess
        import sys
        from elite_access.accessibility import AccessibilityEngine
        from native.scaleform.models import HudTelemetrySnapshot, OrbitalHudSnapshot

        repo_root = Path(__file__).resolve().parents[1]
        probe_code = (
            'import sys, elite_access.runtime, elite_access.runtime.hotkeys; '
            'loaded = [m for m in sys.modules if m == "native.scaleform" or m.startswith("native.scaleform.")]; '
            'print("LOADED=" + ",".join(sorted(loaded)))'
        )
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang, check='cold_import'):
                env = dict(os.environ)
                env['ELITE_ACCESS_LANG'] = lang
                env['PYTHONPATH'] = os.pathsep.join([str(repo_root / 'src'), str(repo_root)])
                proc = subprocess.run(
                    [sys.executable, '-c', probe_code],
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                    timeout=20,
                )
                self.assertEqual(proc.stdout.strip(), 'LOADED=', proc.stdout + proc.stderr)

        # Verify both lazy Scaleform hotkey paths still format output identically in KO and EN.
        for lang, expected_att, expected_spd in (
            ('ko', '수평 유도음 켜짐', '속도 150'),
            ('en', 'Horizon audio beacon on', 'Speed 150'),
        ):
            with self.subTest(lang=lang, check='lazy_hotkeys'), use_language(lang):
                self.assertTrue(self.worker.start_cycle())
                orig_provider = self.worker.provider
                orig_beacon = self.worker.horizon_beacon
                try:
                    real_engine = AccessibilityEngine(
                        expected_build_id=self.worker.install['build_id'],
                        expected_session_id=self.config['session_id'],
                    )
                    self.worker.engine = real_engine
                    self.worker.dashboard = ShipDashboard(real_engine)
                    fake_provider = Mock(spec=UIProvider)
                    fake_provider._compass_streaming = False
                    fake_provider.in_text_input.return_value = False
                    fake_provider.latest_compass_snapshot.return_value = None
                    fake_provider.latest_radar_snapshot.return_value = None
                    fake_provider.request_orbital_snapshot.return_value = OrbitalHudSnapshot(
                        active=True, pitch_deg=-15.0, roll_deg=10.0, heading_deg=90.0, validated=True,
                    )
                    fake_provider.request_hud_snapshot.return_value = HudTelemetrySnapshot(
                        speed_text='150', validated=True,
                    )
                    fake_provider.stop.return_value = ProviderStopProof(
                        no_attach_verified=True, recovery_required=False, detail='stub',
                    )
                    self.worker.provider = fake_provider
                    fake_horizon = Mock()
                    fake_horizon.set_enabled.return_value = True
                    fake_horizon.status.return_value = {'enabled': True}
                    self.worker.horizon_beacon = fake_horizon
                    self.worker._horizon_beacon_enabled = False
                    speech = self.attach_mock_speech()

                    with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']):
                        self.worker._handle_attitude_beacon_toggle()
                    att_texts = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
                    self.assertTrue(any(expected_att in s for s in att_texts), att_texts)

                    speech.enqueue.reset_mock()
                    self.worker._handle_hud_hotkey('speed')
                    hud_texts = [m.text for call in speech.enqueue.call_args_list for m in call.args[0]]
                    self.assertTrue(any(expected_spd in s for s in hud_texts), hud_texts)
                finally:
                    self.worker.horizon_beacon = orig_beacon
                    self.worker.provider = orig_provider
                    self.assertTrue(self.worker.pause())

    def test_monitor_foreground_gating_uses_shared_foreground_pid_mock_ko_en(self):
        from types import SimpleNamespace
        from elite_access.accessibility import AccessibilityEngine

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                self.assertTrue(self.worker.start_cycle())
                orig_prox = self.worker.proximity_beacon
                try:
                    real_engine = AccessibilityEngine(
                        expected_build_id=self.worker.install['build_id'],
                        expected_session_id=self.config['session_id'],
                    )
                    real_engine.consume(Observation(
                        self.worker.install['build_id'], self.config['session_id'], 1, common.now(),
                        'status', 'Status', {
                            'event': 'Status', 'timestamp': common.now(),
                            'Flags': (1 << 24), 'Flags2': 0, 'GuiFocus': 0,
                        },
                    ))
                    self.worker.engine = real_engine
                    self.worker.controller = AssistiveController(real_engine, mode='product')
                    self.worker.dashboard = ShipDashboard(real_engine)
                    self.worker._awaiting_cockpit_location = False
                    self.worker._proximity_audio_enabled = True
                    self.worker._proximity_error_announced = False
                    self.worker.input_observer = None
                    self.attach_mock_speech()

                    fake_prox = Mock()
                    fake_prox.enabled = True
                    fake_prox.status.return_value = {'enabled': True, 'backend_error': None}
                    self.worker.proximity_beacon = fake_prox

                    def _prox_snap():
                        return SimpleNamespace(
                            log_last_index=0, new_log_entries=(), middle_notification=None,
                            right_notification=None, alarm_text=None, flight_alarm_text=None,
                            generic_message=None, danger_visible=False, alarm_active=False,
                            flight_alarm_active=False, missile_alarm_state=0, proximity_alarm_state=1,
                            navigation_alarm_state=0, life_support_visible=False, life_support_time=None,
                            life_support_label=None, objectives=(), headlocked_text=None,
                            tutorial_checklist=(), tutorial_control_info=None,
                        )

                    # Guard against any monitor falling through to live Win32 windows.foreground_pid().
                    with patch('elite_access.windows.foreground_pid', side_effect=AssertionError('unmocked live foreground_pid')):
                        # 1. Foreground active -> proximity audio updates with suppressed=False.
                        self.worker._ship_computer_samples.put(_prox_snap())
                        with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']) as fg_mock:
                            self.worker._poll_ship_computer_monitor()
                        self.assertGreaterEqual(fg_mock.call_count, 1)
                        fake_prox.update_proximity.assert_called_with(1, impact=False, suppressed=False)

                        # 2. Foreground inactive -> proximity audio suppressed deterministically.
                        fake_prox.update_proximity.reset_mock()
                        self.worker._ship_computer_samples.put(_prox_snap())
                        with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid'] + 999) as fg_mock:
                            self.worker._poll_ship_computer_monitor()
                        self.assertGreaterEqual(fg_mock.call_count, 1)
                        fake_prox.update_proximity.assert_called_with(0, impact=False, suppressed=True)

                        # 3. Collision/radar pollers and full worker.poll() all route through shared mock.
                        col_snap = SimpleNamespace(
                            impact_state=0, proximity_state=0, impact_distance_m=None,
                            escape_local_ruf=None, escape_direction_code=None,
                            to_record=lambda: {},
                        )
                        rad_snap = SimpleNamespace(
                            visible=False, blips=(), targeted_position=None,
                            to_record=lambda: {},
                        )
                        self.worker._collision_samples.put(col_snap)
                        self.worker._radar_samples.put(rad_snap)
                        with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=self.identity['pid']) as fg_mock:
                            self.worker._poll_collision_monitor()
                            self.worker._poll_radar_monitor()
                            self.worker.poll()
                        self.assertGreaterEqual(fg_mock.call_count, 2)
                finally:
                    self.worker.proximity_beacon = orig_prox
                    self.assertTrue(self.worker.pause())

    def test_exit_on_stop_preserves_failed_phase_and_error_on_clean_startup_failure(self):
        self.worker._exit_on_stop = True
        self.worker.owned_handle = self.handle
        self.worker.state['game'] = self.identity
        self.worker.state['game_owned'] = True
        self.worker.state['owned_game_handle_retained'] = True
        self.handle.probe.return_value = {
            'status': 'running', 'running': True, 'handle_verified': True, 'identity': self.identity,
        }
        with patch.object(self.worker, 'bootstrap'), \
             patch.object(self.worker, 'start_cycle', side_effect=RuntimeError('startup_boom')), \
             patch.object(self.worker, 'poll') as poll_mock:
            self.worker.run()
        poll_mock.assert_not_called()
        self.assertEqual(self.worker.state['phase'], 'failed')
        self.assertEqual(self.worker.state['last_error'], 'startup_boom')
        self.assertTrue(self.worker.cleanup_proof.complete)
        self.handle.close.assert_called_once()
        self.assertFalse(self.worker.state['owned_game_handle_retained'])

    def test_finally_cleanup_isolates_retained_game_handle_and_store_errors(self):
        for case in ('retained_raises', 'handle_close_raises', 'store_close_raises'):
            with self.subTest(case=case):
                self.worker._exit_on_stop = True
                handle = Mock()
                handle.probe.return_value = {
                    'status': 'running', 'running': True, 'handle_verified': True, 'identity': self.identity,
                }
                handle.matches.return_value = True
                store = Mock()
                self.worker.owned_handle = handle
                self.worker.store = store
                self.worker.state['game'] = self.identity
                self.worker.state['game_owned'] = True
                self.worker.state['owned_game_handle_retained'] = True
                self.worker.state.pop('final_game_check_error', None)
                self.worker.state.pop('handle_close_error', None)
                self.worker.state.pop('store_close_error', None)
                self.worker.stop.clear()
                self.worker.watcher_done.clear()
                if case == 'handle_close_raises':
                    handle.close.side_effect = OSError('handle_close_boom')
                if case == 'store_close_raises':
                    store.close.side_effect = OSError('store_close_boom')
                retained_patch = (
                    patch.object(self.worker, 'retained_game', side_effect=RuntimeError('probe_boom'))
                    if case == 'retained_raises'
                    else patch.object(self.worker, 'retained_game', return_value={'status': 'running', 'running': True})
                )
                with patch.object(self.worker, 'bootstrap', side_effect=RuntimeError('boot_boom')), \
                     retained_patch:
                    self.worker.run()
                handle.close.assert_called_once()
                store.close.assert_called_once()
                if case == 'retained_raises':
                    self.assertEqual(self.worker.state['final_game_check_error'], 'RuntimeError')
                    self.assertFalse(self.worker.state['owned_game_handle_retained'])
                elif case == 'handle_close_raises':
                    self.assertEqual(self.worker.state['handle_close_error'], 'OSError')
                    self.assertTrue(self.worker.state['owned_game_handle_retained'])
                else:
                    self.assertEqual(self.worker.state['store_close_error'], 'OSError')
                    self.assertFalse(self.worker.state['owned_game_handle_retained'])

    def test_maintain_recovery_bounds_permanently_failed_provider_cleanup(self):
        self.worker.cleanup_proof = ProviderStopProof(detail='ui_provider_close_OSError')
        self.worker.provider = Mock()
        self.worker.provider.stop.return_value = ProviderStopProof(detail='ui_provider_close_OSError')
        self.worker.state['cleanup_pending'] = False
        with patch.object(time, 'sleep'):
            self.worker.maintain_recovery()
        self.assertTrue(self.worker.state.get('recovery_exhausted'))
        self.assertEqual(self.worker.state.get('recovery_attempts'), self.worker.RECOVERY_MAX_ATTEMPTS)
        self.assertEqual(self.worker.state['phase'], product.PRODUCT_RECOVERY)
        self.assertEqual(self.worker.provider.stop.call_count, self.worker.RECOVERY_MAX_ATTEMPTS)

    def test_maintain_recovery_bounds_pending_cleanup_at_pending_ceiling(self):
        self.worker.cleanup_proof = ProviderStopProof(pending_jobs=1, detail='worker_still_running')
        self.worker.provider = Mock()
        self.worker.state['cleanup_pending'] = True
        with patch.object(self.worker, 'pause', side_effect=lambda **kw: self.worker.state.update(cleanup_pending=True) or False), \
             patch.object(time, 'sleep'):
            self.worker.maintain_recovery()
        self.assertTrue(self.worker.state.get('recovery_exhausted'))
        self.assertEqual(self.worker.state.get('recovery_attempts'), self.worker.RECOVERY_PENDING_MAX_ATTEMPTS)


class RunnerFeedbackBilingualTests(unittest.TestCase):
    def test_failure_reason_classifies_korean_english_and_structured_code(self):
        from elite_access.runner_feedback import PHRASES, RunnerFeedback, failure_reason

        class _CodedError(RuntimeError):
            def __init__(self, msg: str, code: str) -> None:
                super().__init__(msg)
                self.code = code

        with use_language('en'):
            self.assertEqual(failure_reason('Launcher login required')[0], 'launcher')
            self.assertEqual(failure_reason('Game executable SHA-256 hash mismatch')[0], 'build')
            self.assertEqual(failure_reason('Foreground window changed unexpectedly')[0], 'foreground')
            self.assertEqual(failure_reason('Multiple game processes detected')[0], 'multiple_games')
            self.assertEqual(failure_reason('[WinError 5] active.json: Access is denied')[0], 'state_file')
            self.assertEqual(failure_reason(_CodedError('opaque error', 'launcher_authentication_required'))[0], 'launcher')
            self.assertIn('Research test.', PHRASES['observing'])
            res = RunnerFeedback(None).publish({'phase': 'failed', 'last_error': 'Foreground target changed'})
            self.assertEqual(res['reason'], 'foreground')
            self.assertIn('Research test error.', res['text'])
            self.assertIn('foreground target window changed', res['text'].lower())

        with use_language('ko'):
            self.assertEqual(failure_reason('런처 로그인 실패')[0], 'launcher')
            self.assertEqual(failure_reason('Foreground window changed')[0], 'foreground')
            self.assertEqual(failure_reason(_CodedError('opaque', 'multiple_games'))[0], 'multiple_games')
            self.assertIn('연구 시험.', PHRASES['observing'])
            res_ko = RunnerFeedback(None).publish({'phase': 'failed', 'last_error': 'Game executable hash mismatch'})
            self.assertEqual(res_ko['reason'], 'build')
            self.assertIn('연구 시험 오류.', res_ko['text'])
            self.assertIn('실행파일 검사', res_ko['text'])


class ProductPolicyTests(unittest.TestCase):
    def test_no_attach_cleanup_is_explicit_and_contradictions_fail(self):
        self.assertFalse(ProviderStopProof().complete)
        self.assertTrue(UnavailableMenuProvider().stop().complete)
        self.assertFalse(ProviderStopProof(no_attach_verified=True, recovery_required=False, pending_jobs=1).complete)
        self.assertFalse(ProviderStopProof(instrumentation_used=True, no_attach_verified=True,
                                           restoration_verified=True, recovery_required=False).complete)
        self.assertFalse(ProviderStopProof(no_attach_verified=1, recovery_required=False).complete)
        self.assertTrue(ProviderStopProof(instrumentation_used=True, restoration_verified=True,
                                          recovery_required=False).complete)

    def test_no_product_addresses_or_externally_observed_process_option(self):
        with self.assertRaises(ValueError):
            product.ProductWorker({'mode': 'product', 'observe_existing': True})
        with self.assertRaises(ValueError):
            ProductContext.current('build', 'session', True, {'pid': 1, 'creation': 1, 'path': 'file'})

    def test_runtime_mixins_compose_into_product_worker(self):
        import importlib.util
        from elite_access.runtime import (
            AssistsMixin,
            DashboardHelpersMixin,
            DashboardSyncMixin,
            DashboardTacticalSyncMixin,
            FlightMonitorsMixin,
            GameAttachMixin,
            HotkeysMixin,
            LifecycleMixin,
            PollLoopMixin,
            RadarCompassMixin,
            SessionBootstrapMixin,
            SpeechDeliveryMixin,
            TacticalMonitorsMixin,
        )
        self.assertIsNone(importlib.util.find_spec('elite_access.product_runtime'))
        for mixin in (
            LifecycleMixin,
            GameAttachMixin,
            SessionBootstrapMixin,
            PollLoopMixin,
            DashboardHelpersMixin,
            DashboardSyncMixin,
            DashboardTacticalSyncMixin,
            AssistsMixin,
            RadarCompassMixin,
            HotkeysMixin,
            SpeechDeliveryMixin,
            FlightMonitorsMixin,
            TacticalMonitorsMixin,
        ):
            self.assertTrue(issubclass(product.ProductWorker, mixin))
        for attr in (
            'publish',
            'retained_game',
            'bootstrap',
            'poll',
            '_sync_dashboard_context',
            '_dispatch_ship_action',
            '_resolve_live_compass_snapshot',
            '_handle_hud_hotkey',
            'deliver',
            '_poll_ship_computer_monitor',
            '_poll_radar_monitor',
            'run',
        ):
            self.assertTrue(callable(getattr(product.ProductWorker, attr, None)))

    def test_bootstrap_configures_trace_store_without_index_and_with_128mb_cap(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = {
                'mode': 'product',
                'session_id': 'sess-trace-cfg',
                'project': tmpdir,
                'attach_existing': True,
                'auto_launch': False,
            }
            worker = product.ProductWorker(cfg)
            exe_path = Path(tmpdir) / 'EliteDangerous64.exe'
            exe_path.write_bytes(b'MZ-stub')
            install = {
                'install_root': tmpdir,
                'executable': str(exe_path),
                'build_id': 'build-1',
                'present_additions': [],
                'launcher': str(Path(tmpdir) / 'EDLaunch.exe'),
            }
            fake_sig = common.executable_signature(exe_path)
            fake_identity = {'pid': 1, 'creation': 1, 'path': install['executable']}
            ro_handle = Mock(
                can_terminate=False,
                can_read_memory=True,
                probe=Mock(return_value={'status': 'running', 'running': True, 'handle_verified': True, 'identity': fake_identity}),
                matches=Mock(return_value=True),
            )
            with patch.object(session_bootstrap, 'discover_install', return_value=install), \
                 patch.object(session_bootstrap, 'read_bindings', return_value={}), \
                 patch.object(session_bootstrap, 'TraceStore', return_value=Mock(path='fixture-trace')) as trace_cls, \
                 patch.object(session_bootstrap, 'processes', return_value=[fake_identity]), \
                 patch.object(common, 'verify_executable', return_value=fake_sig), \
                 patch.object(OwnedProcessHandle, 'attach_readonly', return_value=ro_handle), \
                 patch.object(worker, 'prepare_output'):
                worker.bootstrap()
            trace_cls.assert_called_once()
            _, kwargs = trace_cls.call_args
            self.assertEqual(kwargs['durable'], False)
            self.assertEqual(kwargs['enable_index'], False)
            self.assertEqual(kwargs['max_bytes'], 128 * 1024 * 1024)

    def test_record_degrades_on_trace_io_sqlite_errors_but_propagates_value_errors(self):
        import sqlite3
        from elite_access.official_data import OfficialOrigin, OfficialSample
        from elite_access.official_ingress import append_official_sample
        from elite_access.protocol import Observation, ProtocolError
        from elite_access.trace import TraceError

        for exc_factory, expected_name in (
            (lambda: TraceError('Trace size limit reached'), 'TraceError'),
            (lambda: OSError('disk full'), 'OSError'),
            (lambda: sqlite3.OperationalError('db locked'), 'OperationalError'),
        ):
            with self.subTest(error=expected_name), tempfile.TemporaryDirectory() as tmpdir:
                worker = product.ProductWorker({
                    'mode': 'product', 'session_id': f'sess-{expected_name}', 'project': tmpdir,
                    'auto_launch': False,
                })
                worker.state['build_id'] = 'build-1'
                worker.store = Mock(build_id='build-1', session_id=f'sess-{expected_name}', _seq=5)
                worker.state['events'] = 5
                worker.store.append.side_effect = exc_factory()

                ts = '2026-12-01T00:00:00Z'
                payload = {'event': 'Docked', 'timestamp': ts, 'StarSystem': 'Sol'}
                import hashlib, json
                canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
                digest = hashlib.sha256(canonical.encode('utf-8')).hexdigest()
                origin = OfficialOrigin(
                    source='journal', reader_run_id='a' * 32, path=str(Path(tmpdir).absolute() / 'Journal.01.log'),
                    device_id='0x1', file_id='0x2', identity_method='os.fstat.st_dev_st_ino',
                    continuity_epoch=1, continuity_reason='new_file', start_offset=0, end_offset=10,
                    raw_sha256=digest, canonical_payload_sha256=digest,
                    read_started_monotonic_ns=1, read_completed_monotonic_ns=2,
                    read_completed_at=ts, revision=1,
                )
                sample = OfficialSample(payload, origin)
                event = append_official_sample(worker.record, sample, source='journal', reader_run_id='a' * 32)
                obs = Observation.from_dict(event)
                self.assertEqual(obs.seq, 6)
                self.assertEqual(obs.source, 'journal')
                self.assertEqual(obs.kind, 'Docked')
                self.assertTrue(worker._trace_degraded)
                self.assertTrue(worker.state['trace_degraded'])
                self.assertEqual(worker.state['trace_error'], expected_name)
                # Subsequent degraded call remains strictly monotonic without retrying broken store.
                worker.store.append.assert_called_once()
                second = worker.record('system', 'followup', {'ok': True})
                self.assertEqual(Observation.from_dict(second).seq, 8)  # receipt used seq 7

        # ValueError / ProtocolError must never be swallowed.
        for bad_exc in (ValueError('bad value'), ProtocolError('bad protocol')):
            with self.subTest(propagate=type(bad_exc).__name__), tempfile.TemporaryDirectory() as tmpdir:
                worker = product.ProductWorker({
                    'mode': 'product', 'session_id': f'sess-prop-{type(bad_exc).__name__}', 'project': tmpdir,
                    'auto_launch': False,
                })
                worker.store = Mock(build_id='build-1', session_id='s', _seq=0)
                worker.store.append.side_effect = bad_exc
                with self.assertRaises(type(bad_exc)):
                    worker.record('system', 'bad', {})
                self.assertFalse(getattr(worker, '_trace_degraded', False))

    def test_poll_companions_drains_reader_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            worker = product.ProductWorker({
                'mode': 'product', 'session_id': 'sess-comp-drain', 'project': tmpdir,
                'auto_launch': False,
            })
            worker.engine = Mock()
            drained = []
            reader = Mock(
                poll_snapshot=Mock(return_value=None),
                latest=Mock(return_value=None),
                drain_diagnostics=Mock(side_effect=lambda: drained.append(True) or []),
            )
            worker.companion_readers = [('Cargo', reader)]
            worker._poll_companions(1.0)
            self.assertEqual(len(drained), 1)
            reader.drain_diagnostics.assert_called_once()


if __name__ == '__main__':
    unittest.main()
