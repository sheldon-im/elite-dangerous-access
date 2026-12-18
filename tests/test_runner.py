import ctypes
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import queue
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from elite_access.environment import read_bindings, bindings_unchanged
from elite_access import windows
from elite_access import runtime_manager
from elite_access.desktop import DesktopCancelled
from elite_access.trace import replay
from elite_access.i18n import use_language


class ResearchStopAcknowledgementTests(unittest.TestCase):
    def test_out_of_band_stop_has_receipt_without_claiming_cleanup(self):
        from elite_access.cli import wait_receipt
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            session = root / 'runtime/sessions/fixture-stop'
            stop = threading.Event()
            command_id = 'a' * 32
            command = {'session_id': 'fixture-stop', 'mode': 'research', 'kind': 'stop', 'id': command_id}
            self.assertTrue(runtime_manager.acknowledge_research_stop(session, 'fixture-stop', command, stop))
            self.assertTrue(stop.is_set())
            receipt = wait_receipt(root, {'session_id': 'fixture-stop', 'queued': command_id}, timeout=0)
            self.assertEqual(receipt['acknowledgement'], 'processed')
            self.assertTrue(receipt['receipt']['success'])
            self.assertIsNone(receipt['receipt']['cleanup_complete'])
            self.assertFalse(receipt['receipt']['game_response_verified'])

    def test_other_owner_cannot_stop_and_untrusted_id_cannot_choose_receipt_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            session = Path(temporary) / 'session'
            for patch in ({'session_id': 'old'}, {'mode': 'product'}):
                stop = threading.Event()
                command = {'session_id': 'current', 'kind': 'stop', 'id': 'a'*32, **patch}
                self.assertFalse(runtime_manager.acknowledge_research_stop(session, 'current', command, stop))
                self.assertFalse(stop.is_set())
            for identity in (None, '../outside', 5, 'a'*31):
                stop = threading.Event()
                command = {'session_id': 'current', 'kind': 'stop', 'id': identity}
                self.assertTrue(runtime_manager.acknowledge_research_stop(session, 'current', command, stop))
                self.assertTrue(stop.is_set())
            self.assertFalse(session.exists())

    def test_receipt_io_failure_never_delays_the_stop_signal_or_claims_success(self):
        stop = threading.Event()
        with patch.object(runtime_manager, 'atomic_json', side_effect=OSError('fixture full disk')):
            with self.assertRaises(OSError):
                runtime_manager.acknowledge_research_stop(Path('unused'), 'current', {
                    'session_id': 'current', 'kind': 'stop', 'id': 'a'*32}, stop)
        self.assertTrue(stop.is_set())

    def test_malformed_marker_is_ignored_and_existing_error_receipt_is_immutable(self):
        with tempfile.TemporaryDirectory() as temporary:
            session = Path(temporary)
            stop = threading.Event()
            for value in ([], 1, None, 'not a command'):
                self.assertFalse(runtime_manager.acknowledge_research_stop(session, 'current', value, stop))
                self.assertFalse(stop.is_set())
            command_id = 'd'*32
            path = session / 'receipts' / (command_id+'.json')
            previous = {'id': command_id, 'success': False, 'error': 'fixture original error'}
            runtime_manager.atomic_json(path, previous)
            original = path.read_bytes()
            self.assertTrue(runtime_manager.acknowledge_research_stop(session, 'current', {
                'session_id': 'current', 'kind': 'stop', 'id': command_id}, stop))
            self.assertTrue(stop.is_set())
            self.assertEqual(path.read_bytes(), original)


class AtomicStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'active.json'
        runtime_manager.atomic_json(self.path, {'version': 'old'})

    def assert_original_intact(self):
        self.assertEqual(json.loads(self.path.read_text(encoding='utf-8')), {'version': 'old'})
        self.assertEqual(list(self.root.glob('*.tmp')), [])

    @unittest.skipUnless(os.name == 'nt', 'requires Windows file sharing semantics')
    def test_actual_reader_without_delete_sharing_is_retried_after_release(self):
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                      ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        kernel.CreateFileW.restype = ctypes.c_void_p
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle.restype = ctypes.c_int
        # A read handle permits other readers/writers but deliberately excludes
        # FILE_SHARE_DELETE, just like the failure boundary in the live session.
        handle = kernel.CreateFileW(str(self.path), 0x80000000, 3, None, 3, 0x80, None)
        self.assertNotEqual(handle, ctypes.c_void_p(-1).value)
        self.assertIsNotNone(handle)
        real_replace = os.replace
        failures = []

        def replace_after_reader(source, destination):
            nonlocal handle
            try:
                return real_replace(source, destination)
            except OSError as error:
                failures.append(error.winerror)
                self.assertEqual(json.loads(self.path.read_text(encoding='utf-8')), {'version': 'old'})
                self.assertTrue(kernel.CloseHandle(handle))
                handle = None
                raise

        try:
            with patch.object(runtime_manager.os, 'replace', side_effect=replace_after_reader) as replace:
                runtime_manager.atomic_json(self.path, {'version': 'new', '문구': '기록'})
            self.assertEqual(replace.call_count, 2)
            self.assertEqual(len(failures), 1)
            self.assertIn(failures[0], {5, 32, 33})
            self.assertEqual(json.loads(self.path.read_text(encoding='utf-8')), {'version': 'new', '문구': '기록'})
            self.assertEqual(list(self.root.glob('*.tmp')), [])
        finally:
            if handle is not None:
                kernel.CloseHandle(handle)

    def test_persistent_sharing_failure_is_bounded_and_preserves_old_file(self):
        error = PermissionError('reader never releases delete sharing')
        error.winerror = 5
        with patch.object(runtime_manager.os, 'replace', side_effect=error) as replace, \
                patch.object(runtime_manager, 'ATOMIC_REPLACE_TIMEOUT', .025):
            with self.assertRaises(PermissionError):
                runtime_manager.atomic_json(self.path, {'version': 'new'})
        self.assertGreater(replace.call_count, 1)
        self.assertLessEqual(replace.call_count, runtime_manager.ATOMIC_REPLACE_MAX_ATTEMPTS)
        self.assert_original_intact()

    def test_unrelated_io_error_is_not_retried(self):
        for error in (PermissionError('not a Windows sharing failure'), OSError('disk full')):
            if not isinstance(error, PermissionError):
                error.winerror = 112
            with self.subTest(error=error), patch.object(runtime_manager.os, 'replace', side_effect=error) as replace, \
                    patch.object(runtime_manager.time, 'sleep') as sleep:
                with self.assertRaises(OSError):
                    runtime_manager.atomic_json(self.path, {'version': 'new'})
                replace.assert_called_once()
                sleep.assert_not_called()
                self.assert_original_intact()

    def test_serialization_or_flush_failure_never_publishes_partial_json(self):
        with self.assertRaises(ValueError):
            runtime_manager.atomic_json(self.path, {'invalid': float('nan')})
        self.assert_original_intact()
        with patch.object(runtime_manager.os, 'fsync', side_effect=OSError('flush failed')):
            with self.assertRaises(OSError):
                runtime_manager.atomic_json(self.path, {'version': 'new'})
        self.assert_original_intact()

    def test_existing_temporary_file_is_neither_overwritten_nor_removed(self):
        other = self.root / 'active.json.fixed.tmp'
        other.write_text('belongs to another writer', encoding='utf-8')
        with patch.object(runtime_manager.uuid, 'uuid4', return_value=SimpleNamespace(hex='fixed')):
            with self.assertRaises(FileExistsError):
                runtime_manager.atomic_json(self.path, {'version': 'new'})
        self.assertEqual(other.read_text(encoding='utf-8'), 'belongs to another writer')
        self.assertEqual(json.loads(self.path.read_text(encoding='utf-8')), {'version': 'old'})

    def test_exclusive_receipt_publication_preserves_a_writer_between_prepare_and_publish(self):
        path = self.root / 'receipt.json'
        prepared, release = threading.Event(), threading.Event()
        original_link = os.link
        errors = []
        def delayed_link(source, destination):
            prepared.set()
            if not release.wait(2): raise TimeoutError('fixture publication wait')
            return original_link(source, destination)
        def writer():
            try:
                runtime_manager.atomic_json(path, {'success': True}, replace_existing=False)
            except Exception as error:
                errors.append(error)
        with patch.object(runtime_manager.os, 'link', side_effect=delayed_link):
            thread = threading.Thread(target=writer)
            thread.start()
            try:
                self.assertTrue(prepared.wait(2))
                self.assertFalse(path.exists())  # No partial receipt is public.
                runtime_manager.atomic_json(path, {'success': False, 'error': 'first writer'})
                original = path.read_bytes()
            finally:
                release.set(); thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(self.root.glob('*.tmp')), [])

    def test_exclusive_receipt_publication_contains_complete_json_after_temporary_unlink(self):
        path = self.root / 'receipt.json'
        runtime_manager.atomic_json(path, {'success': True, 'text': 'complete'}, replace_existing=False)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'success': True, 'text': 'complete'})
        self.assertEqual(list(self.root.glob('*.tmp')), [])


class StateReadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        self.path = self.project / 'runtime' / 'active.json'
        self.session = self.project / 'runtime' / 'sessions' / 'product-read-test'
        self.state = {'mode': 'product', 'phase': 'product_observing', 'generation': 7,
                      'session_id': 'product-read-test', 'session_directory': str(self.session),
                      'runner': {'pid': 9, 'path': 'fixture.exe', 'creation': 42},
                      'product_running': True, 'updated_at': '2020-01-01T00:00:00+00:00'}
        runtime_manager.atomic_json(self.path, self.state)
        runtime_manager.atomic_json(self.session / 'state.json', self.state)

    @staticmethod
    def denied(code=None):
        error = PermissionError(13, 'temporary read sharing collision', 'fixture-active.json')
        if code is not None:
            error.winerror = code
        return error

    def test_allowed_errors_retry_without_changing_state_timestamp_or_file(self):
        before = self.path.read_bytes(), self.path.stat().st_mtime_ns
        for code in (5, 32, 33, None):
            error = self.denied(code)
            with self.subTest(code=code), patch.object(Path, 'read_text',
                    side_effect=[error, before[0].decode('utf-8')]) as read, \
                    patch.object(runtime_manager, 'same_process', return_value=True), \
                    patch.object(runtime_manager.time, 'sleep') as sleep, \
                    patch.object(runtime_manager, 'now', side_effect=AssertionError('read cannot renew time')):
                state = runtime_manager.read_state(self.project)
            self.assertEqual(state, {**self.state, 'running': True})
            self.assertEqual(read.call_count, 2)
            sleep.assert_called_once_with(.01)
        self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), before)

    def test_retry_keeps_stale_product_status_stale(self):
        from elite_access.access_cli import product_status
        raw = self.path.read_text(encoding='utf-8')
        with patch.object(Path, 'read_text', side_effect=[self.denied(), raw]), \
                patch.object(runtime_manager, 'same_process', return_value=True), \
                patch.object(runtime_manager.time, 'sleep'):
            state = product_status(self.project)
        self.assertEqual(state['observed_at'], self.state['updated_at'])
        self.assertFalse(state['state_current'])
        self.assertIsNone(state['running'])

    def test_persistent_failure_preserves_first_exception_and_is_attempt_bounded(self):
        first, later = self.denied(32), self.denied(5)
        with patch.object(Path, 'read_text', side_effect=[first, later, later]) as read, \
                patch.object(runtime_manager, 'STATE_READ_MAX_ATTEMPTS', 3), \
                patch.object(runtime_manager.time, 'monotonic', return_value=0), \
                patch.object(runtime_manager.time, 'sleep') as sleep, \
                patch.object(runtime_manager, 'same_process') as identity:
            with self.assertRaises(PermissionError) as caught:
                runtime_manager.read_state(self.project)
        self.assertIs(caught.exception, first)
        self.assertEqual(caught.exception.winerror, 32)
        self.assertEqual(caught.exception.filename, 'fixture-active.json')
        self.assertEqual(read.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        identity.assert_not_called()

    def test_persistent_failure_is_deadline_bounded_even_before_attempt_limit(self):
        error, clock, waits = self.denied(), [0.0], []
        def advance(delay):
            waits.append(delay)
            clock[0] += delay
        with patch.object(Path, 'read_text', side_effect=error) as read, \
                patch.object(runtime_manager, 'STATE_READ_TIMEOUT', .025), \
                patch.object(runtime_manager.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(runtime_manager.time, 'sleep', side_effect=advance):
            with self.assertRaises(PermissionError) as caught:
                runtime_manager.read_state(self.project)
        self.assertIs(caught.exception, error)
        self.assertEqual(read.call_count, 3)
        self.assertAlmostEqual(sum(waits), .025)

    def test_initial_missing_file_is_idle_but_disappearance_after_denial_is_not(self):
        with patch.object(Path, 'read_text', side_effect=FileNotFoundError('initially absent')):
            self.assertEqual(runtime_manager.read_state(self.project), {'phase': 'idle', 'running': False})
        first = self.denied()
        with patch.object(Path, 'read_text', side_effect=[first, FileNotFoundError('disappeared')]), \
                patch.object(runtime_manager.time, 'sleep'):
            with self.assertRaises(PermissionError) as caught:
                runtime_manager.read_state(self.project)
        self.assertIs(caught.exception, first)

    def test_unrelated_io_or_decode_errors_are_not_retried_or_replaced_with_idle(self):
        denied_other = self.denied(112)
        for error in (OSError(28, 'disk failure'), denied_other, UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid')):
            with self.subTest(error=type(error).__name__), \
                    patch.object(Path, 'read_text', side_effect=error) as read, \
                    patch.object(runtime_manager.time, 'sleep') as sleep:
                with self.assertRaises(type(error)) as caught:
                    runtime_manager.read_state(self.project)
                self.assertIs(caught.exception, error)
                read.assert_called_once()
                sleep.assert_not_called()

    def test_partial_json_is_not_retried_until_it_looks_successful(self):
        with patch.object(Path, 'read_text', side_effect=['{"phase":', json.dumps(self.state)]) as read, \
                patch.object(runtime_manager.time, 'sleep') as sleep:
            with self.assertRaises(json.JSONDecodeError):
                runtime_manager.read_state(self.project)
        read.assert_called_once()
        sleep.assert_not_called()

    def test_product_stop_retries_active_and_session_reads_but_only_acknowledges_queue(self):
        original = Path.read_text
        counts = {}
        def collide(path, *args, **kwargs):
            counts[path] = counts.get(path, 0) + 1
            if counts[path] == 1:
                raise self.denied()
            return original(path, *args, **kwargs)
        with patch.object(Path, 'read_text', autospec=True, side_effect=collide), \
                patch.object(runtime_manager, 'same_process', return_value=True), \
                patch.object(runtime_manager.time, 'sleep'):
            result = runtime_manager.send_command(self.project, {'kind': 'stop'}, mode='product')
        self.assertEqual(counts, {self.path: 2, self.session / 'state.json': 2})
        self.assertEqual(result['acknowledgement'], 'queued_only')
        self.assertFalse(result['game_response_verified'])
        marker = json.loads((self.session / 'stop.json').read_text(encoding='utf-8'))
        self.assertEqual(marker['generation'], 7)
        self.assertEqual(marker['id'], result['queued'])

    def test_failed_active_or_session_read_cannot_queue_or_report_stop_success(self):
        original = Path.read_text
        for failing_path in (self.path, self.session / 'state.json'):
            error = self.denied()
            def fail(path, *args, **kwargs):
                if path == failing_path:
                    raise error
                return original(path, *args, **kwargs)
            with self.subTest(path=failing_path), patch.object(Path, 'read_text', autospec=True, side_effect=fail), \
                    patch.object(runtime_manager, 'same_process', return_value=True), \
                    patch.object(runtime_manager, 'STATE_READ_MAX_ATTEMPTS', 2), \
                    patch.object(runtime_manager.time, 'sleep'):
                with self.assertRaises(PermissionError) as caught:
                    runtime_manager.send_command(self.project, {'kind': 'stop'}, mode='product')
            self.assertIs(caught.exception, error)
            self.assertFalse((self.session / 'commands').exists())
            self.assertFalse((self.session / 'stop.json').exists())

    def test_session_generation_changed_during_retry_is_still_rejected(self):
        original = Path.read_text
        # The saved session is replaced during the read collision. The helper
        # must return the actual new content; send_command must revalidate it.
        calls = [0]
        def race(path, *args, **kwargs):
            if path == self.session / 'state.json':
                calls[0] += 1
                if calls[0] == 1:
                    path.write_text(json.dumps({**self.state, 'generation': 8}), encoding='utf-8')
                    raise self.denied(32)
            return original(path, *args, **kwargs)
        with patch.object(Path, 'read_text', autospec=True, side_effect=race), \
                patch.object(runtime_manager, 'same_process', return_value=True), \
                patch.object(runtime_manager.time, 'sleep'):
            with self.assertRaisesRegex(RuntimeError, '관측 세대'):
                runtime_manager.send_command(self.project, {'kind': 'stop'}, mode='product')
        self.assertEqual(calls[0], 2)
        self.assertFalse((self.session / 'commands').exists())
        self.assertFalse((self.session / 'stop.json').exists())

    @unittest.skipUnless(os.name == 'nt', 'requires Windows file sharing semantics')
    def test_actual_denied_read_then_release_uses_new_file_contents(self):
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                      ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        kernel.CreateFileW.restype = ctypes.c_void_p
        kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [ctypes.c_void_p], ctypes.c_int
        handle = kernel.CreateFileW(str(self.path), 0x80000000, 0, None, 3, 0x80, None)
        self.assertIsNotNone(handle)
        self.assertNotEqual(handle, ctypes.c_void_p(-1).value)
        original, failures = Path.read_text, []
        replacement = {**self.state, 'generation': 8, 'updated_at': '2021-01-01T00:00:00+00:00'}
        def read_then_release(path, *args, **kwargs):
            nonlocal handle
            try:
                return original(path, *args, **kwargs)
            except PermissionError as error:
                failures.append(error)
                self.assertTrue(kernel.CloseHandle(handle))
                handle = None
                self.path.write_text(json.dumps(replacement), encoding='utf-8')
                raise
        try:
            with patch.object(Path, 'read_text', autospec=True, side_effect=read_then_release) as read, \
                    patch.object(runtime_manager, 'same_process', return_value=True):
                state = runtime_manager.read_state(self.project)
            self.assertEqual(read.call_count, 2)
            self.assertEqual(len(failures), 1)
            self.assertEqual(state, {**replacement, 'running': True})
        finally:
            if handle is not None:
                kernel.CloseHandle(handle)


class CommandAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        self.session = self.project / 'runtime' / 'sessions' / 'test-session'
        self.state = {'running': True, 'phase': 'observing', 'session_id': 'test-session',
                      'session_directory': str(self.session)}
        self.reader = patch.object(runtime_manager, 'read_state', return_value=self.state)
        self.reader.start()
        self.addCleanup(self.reader.stop)

    def test_every_nonstop_command_is_refused_outside_observing(self):
        for phase in ('preflight', 'launching', 'waiting_for_game', 'failed', 'stopping', 'closed', 'interrupted'):
            self.state['phase'] = phase
            for kind in ('key', 'binding', 'focus', 'capture', 'announce', 'progress', 'observation', 'close'):
                with self.subTest(phase=phase, kind=kind), self.assertRaises(RuntimeError):
                    runtime_manager.send_command(self.project, {'kind': kind})
        self.assertFalse((self.session / 'commands').exists())

    def test_stop_marker_prevents_commands_before_next_heartbeat(self):
        runtime_manager.atomic_json(self.session / 'stop.json', {'session_id': 'test-session'})
        with self.assertRaises(RuntimeError):
            runtime_manager.send_command(self.project, {'kind': 'key'})
        self.assertFalse((self.session / 'commands').exists())

    def test_terminal_session_record_prevents_commands_if_active_file_is_stale(self):
        runtime_manager.atomic_json(self.session / 'state.json', {**self.state, 'phase': 'failed'})
        with self.assertRaises(RuntimeError):
            runtime_manager.send_command(self.project, {'kind': 'capture'})
        self.assertFalse((self.session / 'commands').exists())

    def test_close_request_or_disabled_acceptance_prevents_commands(self):
        for field in ('close_requested', 'accepting_commands'):
            self.state[field] = field == 'close_requested'
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                runtime_manager.send_command(self.project, {'kind': 'announce'})
            del self.state[field]
        self.assertFalse((self.session / 'commands').exists())

    def test_stop_is_allowed_during_failure_and_startup(self):
        for phase in ('failed', 'launching'):
            self.state['phase'] = phase
            result = runtime_manager.send_command(self.project, {'kind': 'stop'})
            marker = json.loads((self.session / 'stop.json').read_text(encoding='utf-8'))
            self.assertEqual(marker['id'], result['queued'])
            self.assertEqual(marker['kind'], 'stop')

    def test_acceptance_is_only_a_queued_request_not_a_game_response(self):
        result = runtime_manager.send_command(self.project, {'kind': 'key', 'key': 'Key_A'})
        request = json.loads((self.session / 'commands' / (result['queued'] + '.json')).read_text(encoding='utf-8'))
        self.assertEqual(request['key'], 'Key_A')
        self.assertEqual(result['acknowledgement'], 'queued_only')
        self.assertFalse(result['game_response_verified'])
        self.assertFalse((self.session / 'receipts').exists())


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def preset(self, name, key, *, version="4.0", modifier=""):
        path = self.root / f"{name}.{version}.binds"
        path.write_text(f'<Root PresetName="{name}" MajorVersion="{version.split(".")[0]}">'
                        f'<PitchUpButton><Primary Device="Keyboard" Key="{key}">{modifier}</Primary></PitchUpButton>'
                        '</Root>', encoding="utf-8")
        return path

    def test_four_contexts_use_their_own_presets(self):
        (self.root / "StartPreset.4.start").write_text("General\nShip\nSurface\nFoot\n", encoding="utf-8")
        for name, key in (("General", "Key_A"), ("Ship", "Key_B"), ("Surface", "Key_C"), ("Foot", "Key_D")):
            self.preset(name, key)
        result = read_bindings(self.root)
        self.assertTrue(result["confirmed"])
        keys = [result["actions_by_context"][context]["PitchUpButton"][0]["key"]
                for context in ("general", "ship", "srv", "on_foot")]
        self.assertEqual(keys, ["Key_A", "Key_B", "Key_C", "Key_D"])
        self.assertEqual(result["actions"]["PitchUpButton"][0]["key"], "Key_A")

    def test_generation_four_selector_does_not_read_legacy_preset(self):
        (self.root / "StartPreset.start").write_text("Legacy", encoding="utf-8")
        (self.root / "StartPreset.4.start").write_text("Current", encoding="utf-8")
        self.preset("Legacy", "Key_A", version="3.0")
        self.preset("Current", "Key_B", version="3.0")
        self.preset("Current", "Key_C", version="4.0")
        result = read_bindings(self.root)
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["actions"]["PitchUpButton"][0]["key"], "Key_C")

    def test_empty_middle_slot_does_not_shift_contexts(self):
        (self.root / "StartPreset.4.start").write_text("General\n\nSurface\nFoot\n", encoding="utf-8")
        self.preset("General", "Key_A")
        result = read_bindings(self.root)
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["actions"], {})

    def test_missing_context_is_explicit_and_not_substituted(self):
        (self.root / "StartPreset.4.start").write_text("General\nShip\nSurface\nFoot\n", encoding="utf-8")
        self.preset("General", "Key_A")
        result = read_bindings(self.root)
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["actions_by_context"]["ship"], {})
        self.assertIn("Ship", result["unresolved_presets"])

    def test_default_preset_match_is_exact_not_prefix(self):
        (self.root / "StartPreset.4.start").write_text("KeyboardMouseOnly", encoding="utf-8")
        install = self.root / "game"
        schemes = install / "Products" / "elite-dangerous-odyssey-64" / "ControlSchemes"
        schemes.mkdir(parents=True)
        for name, key in (("KeyboardMouseOnly", "Key_A"), ("KeyboardMouseOnlyYaw", "Key_B")):
            (schemes / f"{name}.binds").write_text(f'<Root PresetName="{name}" MajorVersion="4"><UIUp><Primary Device="Keyboard" Key="{key}"/></UIUp></Root>', encoding="utf-8")
        result = read_bindings(self.root, install)
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["actions"]["UIUp"][0]["key"], "Key_A")

    def test_nonkeyboard_modifier_is_not_silently_removed(self):
        (self.root / "StartPreset.4.start").write_text("Custom", encoding="utf-8")
        self.preset("Custom", "Key_A", modifier='<Modifier Device="Joystick" Key="Joy_1"/>')
        self.assertNotIn("PitchUpButton", read_bindings(self.root)["actions"])

    def test_selector_and_binding_changes_invalidate_confirmed_result(self):
        selector = self.root / "StartPreset.4.start"
        selector.write_text("Custom", encoding="utf-8")
        file = self.preset("Custom", "Key_A")
        result = read_bindings(self.root)
        self.assertTrue(bindings_unchanged(result))
        file.write_text(file.read_text(encoding="utf-8").replace("Key_A", "Key_B"), encoding="utf-8")
        self.assertFalse(bindings_unchanged(result))
        result = read_bindings(self.root)
        selector.write_text("Another", encoding="utf-8")
        self.assertFalse(bindings_unchanged(result))

    def test_ambiguous_legacy_generation_is_not_guessed(self):
        (self.root / "StartPreset.start").write_text("Custom", encoding="utf-8")
        self.preset("Custom", "Key_A", version="3.0")
        self.preset("Custom", "Key_B", version="4.0")
        self.assertFalse(read_bindings(self.root)["confirmed"])


class InputGuardTests(unittest.TestCase):
    def setUp(self):
        self.target = {"pid": 42, "creation": 1234, "path": r"C:\Game\EliteDangerous64.exe"}
        self.stop = threading.Event()
        self.guard = windows.InputGuard(self.target, self.stop)
        self.same_process_impl = windows.same_process
        self.identity = patch.object(windows, "same_process", return_value=True).start()
        self.foreground = patch.object(windows, "foreground_pid", return_value=42).start()
        self.send = patch.object(self.guard, "_send").start()
        self.addCleanup(patch.stopall)

    def test_wrong_foreground_or_identity_sends_nothing(self):
        self.foreground.return_value = 7
        with self.assertRaises(RuntimeError):
            self.guard.press("Key_A")
        self.send.assert_not_called()
        self.foreground.return_value = 42
        self.identity.return_value = False
        with self.assertRaises(RuntimeError):
            self.guard.press("Key_A")
        self.send.assert_not_called()

    def test_stop_before_input_sends_nothing(self):
        self.stop.set()
        with self.assertRaises(RuntimeError):
            self.guard.press("Key_A")
        self.send.assert_not_called()

    def test_modifiers_and_primary_are_released_in_reverse_order(self):
        self.guard.press("Key_A", ["Key_LeftControl", "Key_LeftShift"], seconds=.001)
        self.assertEqual([(call.args[0], call.kwargs.get("up", False)) for call in self.send.call_args_list],
                         [("Key_LeftControl", False), ("Key_LeftShift", False), ("Key_A", False),
                          ("Key_A", True), ("Key_LeftShift", True), ("Key_LeftControl", True)])
        self.assertEqual(self.guard.held, [])

    def test_primary_failure_releases_already_delivered_modifier(self):
        def simulate(key, up=False):
            if key == "Key_A" and not up:
                raise OSError("injected failure")
        self.send.side_effect = simulate
        with self.assertRaises(OSError):
            self.guard.press("Key_A", ["Key_LeftControl"])
        self.assertEqual(self.send.call_args_list[-1].args, ("Key_LeftControl",))
        self.assertTrue(self.send.call_args_list[-1].kwargs["up"])
        self.assertEqual(self.guard.held, [])

    def test_key_up_failure_remains_recoverable_and_sets_stop(self):
        self.guard.held = ["Key_LeftControl", "Key_A"]
        def simulate(key, up=False):
            if key == "Key_LeftControl":
                raise OSError("injected key-up failure")
        self.send.side_effect = simulate
        with self.assertRaises(OSError):
            self.guard.release_all()
        self.assertEqual(self.guard.held, ["Key_LeftControl"])
        self.assertTrue(self.stop.is_set())
        self.send.side_effect = None
        self.guard.release_all()
        self.assertEqual(self.guard.held, [])

    def test_stop_mid_hold_releases_key_and_reports_interruption(self):
        with patch.object(self.stop, "wait", return_value=True):
            with self.assertRaises(RuntimeError):
                self.guard.press("Key_A", seconds=.1)
        self.assertEqual(self.guard.held, [])
        self.assertTrue(self.send.call_args_list[-1].kwargs["up"])

    def test_foreground_change_mid_hold_is_not_success(self):
        self.foreground.side_effect = [42, 7]
        with self.assertRaises(RuntimeError):
            self.guard.press("Key_A", seconds=.1)
        self.assertEqual(self.guard.held, [])

    def test_unknown_keys_or_invalid_hold_do_not_send_input(self):
        for key, duration in (("Key_Unsupported", .1), ("Key_A", 0), ("Key_A", 3), ("Key_A", float("nan"))):
            with self.assertRaises(ValueError):
                self.guard.press(key, seconds=duration)
        self.send.assert_not_called()

    def test_pid_reuse_is_not_the_same_process(self):
        with patch.object(windows, "process_identity", return_value={**self.target, "creation": 9999}):
            self.assertFalse(self.same_process_impl(self.target))

    def test_hotkey_conflict_prevents_runner_ready(self):
        if windows.os.name != "nt":
            self.skipTest("Windows hotkey registration")
        fake_user = SimpleNamespace(RegisterHotKey=Mock(return_value=0), UnregisterHotKey=Mock(return_value=1))
        with patch.object(windows, "user", fake_user):
            with self.assertRaisesRegex(windows.HotkeyConflictError, r"Ctrl\+Alt\+F12"):
                with windows.StopHotkey(self.stop):
                    self.fail("Conflicting stop key must not enter the live section")

    def test_stop_key_conflict_names_every_taken_key_and_releases_the_rest(self):
        if windows.os.name != "nt":
            self.skipTest("Windows hotkey registration")
        # F12 taken, F9 free, F10 taken, F11 free: all keys are probed in one pass.
        fake_user = SimpleNamespace(
            RegisterHotKey=Mock(side_effect=[0, 1, 0, 1]),
            UnregisterHotKey=Mock(return_value=1),
        )
        with patch.object(windows, "user", fake_user), use_language("en"):
            with self.assertRaises(windows.HotkeyConflictError) as raised:
                with windows.StopHotkey(self.stop, queue.SimpleQueue()):
                    self.fail("Conflicting stop key must not enter the live section")
        self.assertIn("hotkeys Ctrl+Alt+F10, Ctrl+Alt+F12,", str(raised.exception))
        self.assertNotIn("F9", str(raised.exception))
        self.assertEqual([call.args[1] for call in fake_user.UnregisterHotKey.call_args_list], [2, 4])

    def test_assistive_key_conflict_keeps_free_keys_and_warns(self):
        if windows.os.name != "nt":
            self.skipTest("Windows hotkey registration")
        # F12 and F9 free, F10 taken, F11 free.
        fake_user = SimpleNamespace(
            RegisterHotKey=Mock(side_effect=[1, 1, 0, 1]),
            UnregisterHotKey=Mock(return_value=1),
            PeekMessageW=Mock(return_value=0),
        )
        with patch.object(windows, "user", fake_user), use_language("en"):
            with windows.StopHotkey(self.stop, queue.SimpleQueue()) as hotkeys:
                self.assertIsNone(hotkeys.error)
                self.assertIn("hotkey Ctrl+Alt+F10, so that key is not working", hotkeys.warning)
                fake_user.UnregisterHotKey.assert_not_called()
        self.assertEqual(sorted(call.args[1] for call in fake_user.UnregisterHotKey.call_args_list), [1, 2, 4])

    def test_no_conflict_has_no_warning(self):
        if windows.os.name != "nt":
            self.skipTest("Windows hotkey registration")
        fake_user = SimpleNamespace(
            RegisterHotKey=Mock(return_value=1),
            UnregisterHotKey=Mock(return_value=1),
            PeekMessageW=Mock(return_value=0),
        )
        with patch.object(windows, "user", fake_user):
            with windows.StopHotkey(self.stop, queue.SimpleQueue()) as hotkeys:
                self.assertIsNone(hotkeys.warning)
                self.assertIsNone(hotkeys.error)

    def test_hotkey_messages_name_every_taken_key_in_both_languages(self):
        for lang, expected in (("en", "Intel graphics"), ("ko", "인텔 그래픽")):
            with self.subTest(lang=lang), use_language(lang):
                for message in (windows.hotkey_conflict_message(["F9", "F12"]),
                                windows.hotkey_unbound_message(["F9", "F11"])):
                    self.assertIn(expected, message)
                self.assertIn("Ctrl+Alt+F9, Ctrl+Alt+F12", windows.hotkey_conflict_message(["F9", "F12"]))
                self.assertIn("Ctrl+Alt+F9, Ctrl+Alt+F11", windows.hotkey_unbound_message(["F9", "F11"]))

    def test_hotkey_messages_use_singular_for_one_key(self):
        with use_language("en"):
            self.assertIn("accessibility hotkey Ctrl+Alt+F12,", windows.hotkey_conflict_message(["F12"]))
            one = windows.hotkey_unbound_message(["F11"])
            self.assertIn("so that key is not working", one)
            self.assertIn("To get it back", one)
            two = windows.hotkey_unbound_message(["F9", "F11"])
            self.assertIn("hotkeys Ctrl+Alt+F9, Ctrl+Alt+F11, so those keys are not working", two)
            self.assertIn("To get them back", two)

    @unittest.skipUnless(ctypes.sizeof(ctypes.c_void_p) == 8, "x64 layout")
    def test_x64_input_layout_matches_windows_abi(self):
        self.assertEqual(ctypes.sizeof(windows.INPUT), 40)
        self.assertEqual(ctypes.sizeof(windows.KEYBDINPUT), 24)


@unittest.skipUnless(windows.os.name == "nt", "Windows process identity API")
class ProcessIdentityTests(unittest.TestCase):
    def test_exited_process_is_not_alive_and_handle_is_closed(self):
        def exit_code(handle, output):
            output._obj.value = 0
            return 1

        fake_kernel = SimpleNamespace(
            OpenProcess=Mock(return_value=0x123456789),
            GetExitCodeProcess=Mock(side_effect=exit_code),
            QueryFullProcessImageNameW=Mock(),
            CloseHandle=Mock(),
        )
        with patch.object(windows, "kernel", fake_kernel):
            self.assertIsNone(windows.process_identity(42))
        fake_kernel.QueryFullProcessImageNameW.assert_not_called()
        fake_kernel.CloseHandle.assert_called_once_with(0x123456789)

    def test_exit_code_query_failure_is_not_treated_as_active(self):
        fake_kernel = SimpleNamespace(
            OpenProcess=Mock(return_value=0x123456789),
            GetExitCodeProcess=Mock(return_value=0),
            QueryFullProcessImageNameW=Mock(),
            CloseHandle=Mock(),
        )
        with patch.object(windows, "kernel", fake_kernel):
            self.assertIsNone(windows.process_identity(42))
        fake_kernel.QueryFullProcessImageNameW.assert_not_called()
        fake_kernel.CloseHandle.assert_called_once_with(0x123456789)


class WorkerLifecycleTests(unittest.TestCase):
    """Exercise the actual coordinator with fake desktop/process boundaries."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        self.exe = self.project / "game.exe"
        self.exe.write_bytes(b"test fixture, not a game executable")
        self.target = {"pid": 42, "creation": 123, "path": str(self.exe)}
        self.alive = False
        self.desktop_calls = []
        self.key_calls = []

    def run_fixture(self, *, existing=False, reader_failure=False, stop_during_launcher=False, stop_during_play=False,
                    replace_executable_during_launcher=False, replace_executable_after_play=False,
                    preserve_executable_stat=False, game_delay=0, game_never_starts=False,
                    ancestry_valid=True, play_exception_after_start=False, capture_records=None,
                    commands=(), bindings=None, nvda_available=False, hotkeys=(),
                    close_keeps_game_running=False, identity_unknown_after_close=False,
                    exit_query_fails_after_close=False, process_exit_code=0, ui_event_result=None,
                    launcher_error=None, official_payloads=None, witness_exit_patch=None,
                    witness_close_failure=False, owned_handle_close_failure=False,
                    capture_cleanup_failure=False, held_keys_on_cleanup=False, trace_close_failure=False):
        owner = self
        self.alive = existing
        self.play_pending = False
        self.product_sources = []
        self.official_states = {}
        self.native_jobs_closed = False
        self.feedback_calls = []
        self.handled_hotkeys = []
        self.close_requested = False
        self.exit_witness_closed = False
        self.owned_handle_acquired = False
        self.owned_handle_closed = False
        self.ui_event_calls = []
        session = self.project / "runtime" / "sessions" / "fixture-session"
        for number, command in enumerate(commands):
            runtime_manager.atomic_json(session / "commands" / f"{number:04d}.json", {
                "id": str(number), "session_id": "fixture-session", "created_at": runtime_manager.now(), **command,
            })

        class FakeDesktop:
            def __init__(self, project):
                pass

            def launcher(self, path, *, stop=None):
                owner.assertIs(stop, owner.stop, "launcher readiness must receive the worker stop signal")
                if replace_executable_during_launcher:
                    old_stat = owner.exe.stat()
                    owner.exe.write_bytes(b'X' * old_stat.st_size if preserve_executable_stat else b"changed fixture executable, never launched")
                    if preserve_executable_stat:
                        os.utime(owner.exe, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
                if stop_during_launcher:
                    runtime_manager.atomic_json(session / "stop.json", {"session_id": "fixture-session", "kind": "stop"})
                    owner.assertTrue(owner.stop.wait(1), "stop marker watcher did not respond during launcher wait")
                if launcher_error is not None:
                    raise launcher_error
                if stop_during_launcher:
                    raise DesktopCancelled('중지 요청으로 런처 작업을 취소했습니다.')
                return {"pid": 12, "creation": 77, "path": path}

            def call(self, action, target):
                owner.desktop_calls.append(action)
                if action == "play":
                    if official_payloads:
                        directory = owner.project / 'empty-journals'
                        directory.mkdir(exist_ok=True)
                        for source, payload in official_payloads.items():
                            path = directory / ('Status.json' if source == 'status' else 'Journal.fixture.log')
                            path.write_text(json.dumps(payload) + '\n', encoding='utf-8')
                    owner.alive = not game_never_starts and game_delay <= 0
                    owner.play_pending = not game_never_starts and game_delay > 0
                    owner.visible_after = time.monotonic() + game_delay
                    if replace_executable_after_play:
                        owner.exe.write_bytes(b"build changed after Play")
                    if stop_during_play:
                        owner.stop.set()
                    if play_exception_after_start:
                        raise RuntimeError("helper failed after dispatch")
                    return {"kind": "launcher", "product": "Elite Dangerous: Horizons (FORC-FDEV-DO-38-IN-40)",
                            "button": "Play", "enabled": True, "play_requested": True}
                elif action == "close":
                    owner.close_requested = True
                    owner.alive = close_keeps_game_running
                return {"action": action, "requested": True}

        class FakeExitWitness:
            def __init__(self, target):
                self.identity = dict(target)

            def probe(self):
                result = {'identity': self.identity, 'status': 'running', 'running': True,
                          'method': 'verified_handle_wait', 'handle_verified': True,
                          'signaled': False, 'exit_code': None}
                if owner.close_requested and exit_query_fails_after_close:
                    return {**result, 'status': 'unknown', 'running': None, 'signaled': None,
                            'error': 'injected_wait_failure'}
                if not owner.alive:
                    return {**result, 'status': 'exited', 'running': False, 'signaled': True,
                            'exit_code': process_exit_code, **(witness_exit_patch or {})}
                return result

            def close(self):
                if witness_close_failure:
                    raise OSError('injected exit witness close failure')
                owner.exit_witness_closed = True

        class FakeHotkey:
            def __init__(self, stop, command_queue=None):
                owner.stop = stop
                for command in hotkeys:
                    command_queue.put(command)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        class FakeOwnedHandle:
            @classmethod
            def acquire(cls, target, *, launch, provenance):
                owner.assertTrue(provenance['verified'])
                owner.assertTrue(provenance['parent_link_verified'])
                owner.assertEqual(provenance['game'], target)
                owner.owned_handle_acquired = True
                return cls()

            def close(self):
                if owned_handle_close_failure:
                    raise OSError('injected retained owner close failure')
                owner.owned_handle_closed = True

        class FakeUiOperation:
            def __init__(self, project, session, capability, *, publish):
                self.publish = publish

            def run(self, request, stop):
                owner.assertTrue(owner.owned_handle_acquired)
                owner.assertTrue(owner.native_jobs_closed)
                self.publish({'job': str(session / 'ui-events' / ('a' * 32))})
                owner.ui_event_calls.append(request)
                return ui_event_result

        class FakeGuard:
            def __init__(self, target, stop):
                self.held = []

            def release_all(self):
                if held_keys_on_cleanup:
                    self.held = ['Key_A']

            def press(self, key, modifiers=(), seconds=.08):
                owner.key_calls.append((key, tuple(modifiers), seconds))

        class FakeNvdaTransport:
            def __init__(self, path=None):
                owner.nvda_requested = path

            def available(self):
                return nvda_available

            def speak(self, text):
                owner.feedback_calls.append(('speech', text, owner.stop.is_set()))
                return 0

            def braille(self, text):
                owner.feedback_calls.append(('braille', text, owner.stop.is_set()))
                return 0

        class CapturingController(runtime_manager.AssistiveController):
            def __init__(self, engine):
                super().__init__(engine)
                owner.engine = engine

            def consume(self, observation):
                owner.product_sources.append(observation['source'])
                return super().consume(observation)

            def consume_official(self, observation, sample):
                owner.product_sources.append(observation['source'])
                result = super().consume_official(observation, sample)
                owner.official_states[observation['source']] = {
                    entry.id: entry for entry in self.engine.list_states()}
                return result

            def handle_command(self, command):
                owner.handled_hotkeys.append(command)
                return super().handle_command(command)

        class FakeNativeJobs:
            def __init__(self, project, session, game, build_id):
                self.started, self.delivered = False, False

            def start(self, request):
                self.started = True
                return {'job_id': 'fixture-capture', 'request': request, 'product_source': False}

            def poll(self):
                if self.started and not self.delivered:
                    self.delivered = True
                    return list(capture_records), []
                return [], []

            def close(self):
                if capture_cleanup_failure:
                    raise OSError('injected capture cleanup failure')
                owner.native_jobs_closed = True
                return self.poll()

        class FailingReader:
            def __init__(self, *args, **kwargs):
                self.reader_run_id = 'a' * 32

            def poll_samples(self):
                raise OSError("injected reader failure")

        install = {"install_root": str(self.project), "executable": str(self.exe),
                   "launcher": str(self.project / "launcher.exe"),
                   "build_id": hashlib.sha256(self.exe.read_bytes()).hexdigest(), "present_additions": []}

        def fake_processes(name):
            if self.play_pending and time.monotonic() >= self.visible_after:
                self.alive, self.play_pending = True, False
            return [self.target] if self.alive and name == 'EliteDangerous64.exe' else []

        patches = [
            patch.object(runtime_manager, "Desktop", FakeDesktop),
            patch.object(runtime_manager, "StopHotkey", FakeHotkey),
            patch.object(runtime_manager, "InputGuard", FakeGuard),
            patch.object(runtime_manager, "NvdaTransport", FakeNvdaTransport),
            patch.object(runtime_manager, "AssistiveController", CapturingController),
            patch.object(runtime_manager, "ProcessExitWitness", FakeExitWitness),
            patch.object(runtime_manager, 'OwnedProcessHandle', FakeOwnedHandle),
            patch.object(runtime_manager, "discover_install", return_value=install),
            patch.object(runtime_manager, "read_bindings", return_value=bindings or {"confirmed": False, "files": [], "actions": {}}),
            patch.object(runtime_manager, "journal_directory", return_value=self.project / "empty-journals"),
            patch.object(runtime_manager, "process_identity", return_value={"pid": 999, "creation": 1, "path": "fixture-runner"}),
            patch.object(runtime_manager, "current_filetime", return_value=100),
            patch.object(runtime_manager, "process_ancestry", return_value=[{"pid": 12, "creation": 77, "path": str(self.project / "launcher.exe"), "child_pid": 42}] if ancestry_valid else []),
            patch.object(runtime_manager, "processes", side_effect=fake_processes),
            patch.object(runtime_manager, "same_process", side_effect=lambda process:
                         self.alive and not (identity_unknown_after_close and self.close_requested)
                         if process["pid"] == 42 else True),
        ]
        if reader_failure:
            patches.append(patch.object(runtime_manager, "JournalTailer", FailingReader))
        if capture_records is not None:
            patches.append(patch.object(runtime_manager, 'NativeJobs', FakeNativeJobs))
        if trace_close_failure:
            close_trace = runtime_manager.TraceStore.close
            def fail_after_close(store):
                close_trace(store)
                raise OSError('injected trace close failure')
            patches.append(patch.object(runtime_manager.TraceStore, 'close', fail_after_close))
        if ui_event_result is not None:
            from elite_access import ui_events
            patches += [patch.object(ui_events, 'UiEventOperation', FakeUiOperation),
                        patch.object(ui_events, 'GAME_SHA256', install['build_id'])]
        for item in patches:
            item.start()
        try:
            runtime_manager.run_worker({"project": str(self.project), "session_id": "fixture-session",
                                        "observe_existing": existing, "duration": .1})
        finally:
            for item in reversed(patches):
                item.stop()
        return json.loads((self.project / "runtime" / "active.json").read_text(encoding="utf-8"))

    def test_real_official_readers_keep_typed_origin_in_research_trace(self):
        payloads = {
            'journal': {'event': 'Location', 'timestamp': (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
                        'StarSystem': 'Fixture system'},
            'status': {'event': 'Status', 'timestamp': runtime_manager.now(), 'Flags': 1 << 24,
                       'Fuel': {'FuelMain': 3}},
        }
        result = self.run_fixture(official_payloads=payloads)
        self.assertEqual(result['phase'], 'closed')
        self.assertEqual(self.product_sources, ['journal', 'status'])
        path = Path(result['trace_path'])
        rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
        for source, state_id in [('journal', 'location.system'), ('status', 'fuel.main')]:
            row = next(row for row in rows if row['source'] == source)
            self.assertEqual(row['payload'], payloads[source])
            receipt = next(item for item in rows if item['kind'] == 'official_source_receipt'
                           and item['payload']['observation_seq'] == row['seq'])
            evidence = self.official_states[source][state_id].evidence[0]
            self.assertEqual(evidence.origin.to_dict(), receipt['payload']['origin'])
            self.assertEqual(evidence.ingress_timestamp, row['observed_at'])
            self.assertFalse(receipt['payload']['writer_process_verified'])

    def test_ui_observation_owns_recovery_and_closes_collectors_before_start(self):
        result = self.run_fixture(capture_records=[], commands=[{'kind': 'ui-event', 'request': {'test': 1}}],
            ui_event_result={'outcome': 'restored_target_alive', 'restoration_verified': True, 'completion_verified': True})
        self.assertEqual(self.ui_event_calls, [{'test': 1}])
        self.assertTrue(self.owned_handle_closed)
        self.assertTrue(result['instrumentation_restored'])
        self.assertNotIn('native', self.product_sources)

    def test_ui_containment_is_not_reported_as_restoration(self):
        result = self.run_fixture(capture_records=[], commands=[{'kind': 'ui-event', 'request': {}}],
            ui_event_result={'outcome': 'contained_by_target_termination', 'restoration_verified': False})
        self.assertEqual(result['phase'], 'failed')
        self.assertFalse(result['instrumentation_restored'])
        self.assertTrue(self.owned_handle_closed)

    def test_existing_observer_cannot_create_debugger_recovery_authority(self):
        result = self.run_fixture(existing=True, capture_records=[], commands=[{'kind': 'ui-event', 'request': {}}],
            ui_event_result={'outcome': 'restored_target_alive', 'restoration_verified': True})
        self.assertFalse(self.owned_handle_acquired)
        self.assertEqual(self.ui_event_calls, [])
        self.assertTrue(self.alive)

    def test_owned_game_is_closed_after_bounded_session(self):
        result = self.run_fixture()
        self.assertEqual(result["phase"], "closed")
        self.assertIsNone(result["last_error"])
        self.assertEqual(self.desktop_calls, ["play", "close"])
        self.assertFalse(self.alive)
        self.assertIsNone(self.nvda_requested)
        self.assertEqual(result['nvda'], 'unavailable')
        self.assertTrue(result['final_build_verified'])
        self.assertTrue(self.exit_witness_closed)
        self.assertTrue(result['game_exit']['signaled'])
        self.assertEqual(result['game_exit']['exit_code'], 0)

    def test_pid_lookup_failure_during_cleanup_cannot_be_promoted_to_exit(self):
        with patch.object(runtime_manager, 'CLOSE_TIMEOUT', .01):
            result = self.run_fixture(close_keeps_game_running=True, identity_unknown_after_close=True)
        self.assertEqual(result['phase'], 'failed')
        self.assertTrue(result['game_still_running'])
        self.assertEqual(result['game_exit']['status'], 'running')
        self.assertTrue(self.alive)
        events = replay(result['trace_path'], strict=True).records
        self.assertFalse(any(row['kind'] == 'process_exit_verified' for row in events))

    def test_unknown_wait_during_cleanup_cannot_be_promoted_to_exit(self):
        result = self.run_fixture(exit_query_fails_after_close=True)
        self.assertEqual(result['phase'], 'failed')
        self.assertIsNone(result['game_still_running'])
        self.assertEqual(result['game_exit']['status'], 'unknown')
        self.assertTrue(self.exit_witness_closed)
        events = replay(result['trace_path'], strict=True).records
        self.assertFalse(any(row['kind'] == 'process_exit_verified' for row in events))

    def test_nonzero_exit_code_is_not_a_successful_normal_exit(self):
        result = self.run_fixture(process_exit_code=0xc0000005)
        self.assertEqual(result['phase'], 'failed')
        self.assertFalse(result['game_still_running'])
        self.assertEqual(result['game_exit']['exit_code'], 0xc0000005)
        events = replay(result['trace_path'], strict=True).records
        exited = next(row['payload'] for row in events if row['kind'] == 'process_exit_verified')
        self.assertTrue(exited['expected'])
        self.assertEqual(exited['exit_code'], 0xc0000005)

    def test_reader_failure_still_closes_owned_game(self):
        result = self.run_fixture(reader_failure=True)
        self.assertEqual(result["phase"], "failed")
        self.assertIn("injected reader failure", result["last_error"])
        self.assertEqual(self.desktop_calls, ["play", "close"])
        self.assertFalse(self.alive)
        self.assertEqual(result['game_exit_classification'], 'normal')

    def test_transient_state_replacement_failure_does_not_end_worker(self):
        replace_impl = runtime_manager.os.replace
        failures = []

        def transient(source, destination):
            if Path(destination).name == 'active.json' and not failures:
                state = json.loads(Path(source).read_text(encoding='utf-8'))
                if state['phase'] == 'observing':
                    failures.append(state['phase'])
                    error = PermissionError('temporary reader collision')
                    error.winerror = 5
                    raise error
            return replace_impl(source, destination)

        with patch.object(runtime_manager.os, 'replace', side_effect=transient):
            result = self.run_fixture()
        self.assertEqual(failures, ['observing'])
        self.assertEqual(result['phase'], 'closed')
        self.assertIsNone(result['last_error'])
        self.assertEqual(self.desktop_calls, ['play', 'close'])

    def test_persistent_state_failure_announces_after_stop_and_still_cleans_up(self):
        from elite_access.i18n import pick
        atomic_impl = runtime_manager.atomic_json
        failed = False
        failed_write_notices = []
        error_marker = pick('연구 시험 오류', 'Research test error')

        def fail_active(path, state):
            nonlocal failed
            if path.name == 'active.json':
                failed = failed or state['phase'] == 'observing'
                if failed:
                    if state['phase'] == 'failed':
                        failed_write_notices.append(any(error_marker in call[1] for call in self.feedback_calls))
                        self.assertTrue(self.stop.is_set())
                    raise PermissionError('[WinError 5] active.json denied persistently')
            return atomic_impl(path, state)

        with patch.object(runtime_manager, 'atomic_json', side_effect=fail_active):
            self.run_fixture(nvda_available=True)
        state = json.loads((self.project / 'runtime' / 'sessions' / 'fixture-session' / 'state.json').read_text(encoding='utf-8'))
        self.assertEqual(state['phase'], 'failed')
        self.assertFalse(state['accepting_commands'])
        self.assertEqual(self.desktop_calls, ['play', 'close'])
        self.assertFalse(self.alive)
        self.assertFalse(self.engine.session_active)
        notices = [call for call in self.feedback_calls if error_marker in call[1]]
        self.assertEqual([call[0] for call in notices], ['speech', 'braille'])
        self.assertTrue(all(call[2] for call in notices))
        self.assertTrue(failed_write_notices and all(failed_write_notices))
        records = replay(state['trace_path'], strict=True).records
        self.assertTrue(any(item['kind'] == 'cleanup_close_requested' for item in records))
        self.assertTrue(any(item['kind'] == 'runner_notice' and item['payload']['phase'] == 'failed' for item in records))

    def test_game_exit_invalidates_session_before_queued_repeat(self):
        owner = self

        class ExitOnObserving(runtime_manager.RunnerFeedback):
            def publish(self, state):
                result = super().publish(state)
                if state['phase'] == 'observing':
                    owner.alive = False
                return result

        with patch.object(runtime_manager, 'RunnerFeedback', ExitOnObserving):
            result = self.run_fixture(hotkeys=['repeat'])
        self.assertEqual(self.handled_hotkeys, [])
        self.assertFalse(self.engine.session_active)
        self.assertEqual(result['phase'], 'closed')
        self.assertIsNone(result['last_error'])
        self.assertEqual(result['game_exit_classification'], 'normal')
        self.assertNotIn('close', self.desktop_calls)
        events = replay(result['trace_path'], strict=True).records
        exit_event = next(row['payload'] for row in events if row['kind'] == 'process_exit_verified')
        self.assertFalse(exit_event['expected'])  # Menu exit was not requested by the coordinator.
        self.assertTrue(exit_event['normal_exit_verified'])

    def spontaneously_exited_fixture(self, **kwargs):
        owner = self
        class MenuExit(runtime_manager.RunnerFeedback):
            def publish(self, state):
                result = super().publish(state)
                if state['phase'] == 'observing':
                    owner.alive = False
                return result
        with patch.object(runtime_manager, 'RunnerFeedback', MenuExit):
            return self.run_fixture(**kwargs)

    def test_menu_exit_nonzero_is_failed_and_still_ends_session_before_repeat(self):
        result = self.spontaneously_exited_fixture(process_exit_code=0xc0000005, hotkeys=['repeat'])
        self.assertEqual(result['phase'], 'failed')
        self.assertEqual(result['last_error'], 'game_exited')
        self.assertEqual(result['game_exit_classification'], 'abnormal')
        self.assertEqual(self.handled_hotkeys, [])
        self.assertFalse(self.engine.session_active)

    def test_menu_exit_zero_with_unknown_or_contradictory_witness_never_closes_normally(self):
        cases = ({'handle_verified': False}, {'signaled': False}, {'exit_code': False},
                        {'status': 'unknown', 'running': None},
                        {'status': 'unknown', 'running': False},
                        {'identity': {**self.target, 'creation': self.target['creation']+1}})
        for number, invalid in enumerate(cases):
            with self.subTest(invalid=invalid):
                result = self.spontaneously_exited_fixture(witness_exit_patch=invalid)
                self.assertEqual(result['phase'], 'failed')
                self.assertEqual(result['game_exit_classification'], 'unknown')
                self.assertIsNone(result['game_still_running'])
                self.assertNotIn('close', self.desktop_calls)
                events = replay(result['trace_path'], strict=True).records
                self.assertFalse(any(row['kind'] == 'process_exit_verified' for row in events))
                # Each iteration needs an isolated session/trace writer.
                if number != len(cases)-1:
                    self.doCleanups(); self.setUp()

    def test_verified_menu_exit_is_not_completion_when_cleanup_is_incomplete(self):
        cases = [dict(witness_close_failure=True), dict(owned_handle_close_failure=True),
                 dict(capture_records=[], capture_cleanup_failure=True), dict(held_keys_on_cleanup=True),
                 dict(trace_close_failure=True)]
        for number, kwargs in enumerate(cases):
            with self.subTest(kwargs=kwargs):
                result = self.spontaneously_exited_fixture(**kwargs)
                self.assertEqual(result['phase'], 'failed')
                self.assertEqual(result['game_exit_classification'], 'normal')
                self.assertIsNotNone(result['last_error'])
                self.assertFalse(result['accepting_commands'])
                if number != len(cases)-1:
                    self.doCleanups(); self.setUp()

    def test_trace_close_failure_preserves_original_worker_error_and_separate_cleanup_evidence(self):
        result = self.run_fixture(reader_failure=True, trace_close_failure=True)
        self.assertEqual(result['phase'], 'failed')
        self.assertIn('injected reader failure', result['last_error'])
        self.assertEqual(result['trace_close_error'], 'injected trace close failure')
        self.assertIn('trace_close_failed', result['trace_error'])
        self.assertEqual(result['game_exit_classification'], 'normal')
        self.assertTrue(self.exit_witness_closed)
        self.assertTrue(self.owned_handle_closed)

    def test_normal_cleanup_also_ends_accessibility_session(self):
        self.run_fixture()
        self.assertFalse(self.engine.session_active)

    def test_existing_observation_never_closes_users_game(self):
        result = self.run_fixture(existing=True)
        self.assertEqual(result["phase"], "closed")
        self.assertFalse(result["game_owned"])
        self.assertEqual(self.desktop_calls, [])
        self.assertTrue(self.alive)

    def test_stop_creates_immediate_session_marker(self):
        session = self.project / "runtime" / "sessions" / "fixture-session"
        state = {"running": True, "session_id": "fixture-session", "session_directory": str(session)}
        with patch.object(runtime_manager, "read_state", return_value=state):
            runtime_manager.send_command(self.project, {"kind": "stop"})
        marker = json.loads((session / "stop.json").read_text(encoding="utf-8"))
        self.assertEqual(marker["kind"], "stop")
        self.assertEqual(marker["session_id"], "fixture-session")

    def test_stop_during_launcher_wait_never_invokes_play(self):
        result = self.run_fixture(stop_during_launcher=True)
        self.assertEqual(result['phase'], 'closed')
        self.assertIsNone(result['last_error'])
        self.assertIsNone(result['game'])
        self.assertFalse(result['game_owned'])
        self.assertNotIn('launch', result)
        self.assertEqual(self.desktop_calls, [])
        self.assertEqual(self.key_calls, [])
        self.assertFalse(self.alive)
        self.assertFalse(self.engine.session_active)
        self.assertFalse(self.owned_handle_acquired)
        self.assertTrue(result['final_build_verified'])
        self.assertTrue(result['instrumentation_restored'])
        events = replay(result['trace_path'], strict=True).records
        self.assertFalse(any(row['kind'] in {'worker_error', 'launcher_play_requested'} for row in events))
        # Normal cleanup must release both the worker and trace writer leases.
        session = self.project / 'runtime/sessions/fixture-session'
        for path in (self.project / 'runtime/coordinator.lock', session / '.writer.lock'):
            with runtime_manager.FileLease(path):
                pass

    def test_launcher_typed_cancel_without_stop_remains_a_failure(self):
        result = self.run_fixture(launcher_error=DesktopCancelled('unexpected readiness cancellation'))
        self.assertEqual(result['phase'], 'failed')
        self.assertEqual(result['last_error'], 'unexpected readiness cancellation')
        self.assertEqual(self.desktop_calls, [])
        self.assertFalse(self.alive)

    def test_launcher_error_after_stop_is_not_swallowed_as_normal_cancellation(self):
        result = self.run_fixture(stop_during_launcher=True,
                                  launcher_error=RuntimeError('injected readiness inspection failure'))
        self.assertEqual(result['phase'], 'failed')
        self.assertEqual(result['last_error'], 'injected readiness inspection failure')
        self.assertEqual(self.desktop_calls, [])
        self.assertFalse(self.alive)

    def test_stop_skips_remaining_focus_commands_in_same_batch(self):
        self.run_fixture(commands=[{"kind": "stop"}, {"kind": "focus"}])
        self.assertNotIn("focus", self.desktop_calls)
        self.assertFalse(self.alive)

    def test_stop_after_play_still_reclaims_just_started_game(self):
        result = self.run_fixture(stop_during_play=True)
        self.assertFalse(self.alive)
        self.assertEqual(self.desktop_calls, ["play", "close"])
        self.assertTrue(result["game_owned"])

    def test_build_change_while_launcher_waits_is_rejected(self):
        result = self.run_fixture(replace_executable_during_launcher=True)
        self.assertEqual(result["phase"], "failed")
        self.assertFalse(self.alive)
        self.assertEqual(self.key_calls, [])

    def test_same_size_and_mtime_replacement_is_detected_by_hash(self):
        result = self.run_fixture(replace_executable_during_launcher=True, preserve_executable_stat=True)
        self.assertEqual(result['phase'], 'failed')
        self.assertNotIn('play', self.desktop_calls)
        self.assertFalse(result['final_build_verified'])

    def test_change_after_play_closes_owned_game_without_sending_input(self):
        result = self.run_fixture(replace_executable_after_play=True)
        self.assertEqual(result['phase'], 'failed')
        self.assertEqual(self.desktop_calls, ['play', 'close'])
        self.assertEqual(self.key_calls, [])

    def test_stopped_launch_waits_for_delayed_game_then_closes_it(self):
        result = self.run_fixture(stop_during_play=True, game_delay=.03)
        self.assertEqual(self.desktop_calls, ['play', 'close'])
        self.assertFalse(self.alive)
        self.assertTrue(result['game_owned'])

    def test_stop_without_game_has_bounded_late_start_observation(self):
        with patch.object(runtime_manager, 'LATE_START_TIMEOUT', .05):
            result = self.run_fixture(stop_during_play=True, game_never_starts=True)
        self.assertEqual(self.desktop_calls, ['play'])
        self.assertTrue(result['late_start_observation_complete'])
        self.assertEqual(result['phase'], 'closed')

    def test_missing_launcher_parent_proof_never_claims_or_closes_game(self):
        result = self.run_fixture(ancestry_valid=False)
        self.assertEqual(self.desktop_calls, ['play'])
        self.assertTrue(self.alive)
        self.assertFalse(result['game_owned'])
        self.assertEqual(result['phase'], 'failed')

    def test_play_helper_exception_after_dispatch_still_closes_owned_game(self):
        result = self.run_fixture(play_exception_after_start=True)
        self.assertEqual(self.desktop_calls, ['play', 'close'])
        self.assertFalse(self.alive)
        self.assertTrue(result['game_owned'])
        self.assertEqual(result['phase'], 'failed')

    def test_native_capture_is_recorded_during_cleanup_but_never_sent_to_product(self):
        records = [{'kind': 'native_sample', 'observed_at': runtime_manager.now(),
                    'payload': {'bytes_hex': '00', 'product_source': False, 'runtime_semantics': None}}]
        result = self.run_fixture(capture_records=records, commands=[
            {'kind': 'capture', 'request': {'mode': 'identity', 'questions': ['fixture only']}},
            {'kind': 'stop'},
        ])
        evidence = replay(result['trace_path'], strict=True).records
        self.assertEqual([item['kind'] for item in evidence if item['source'] == 'native'], ['native_sample'])
        self.assertEqual(self.product_sources, [])
        self.assertTrue(self.native_jobs_closed)
        self.assertFalse(any(item['kind'] == 'speech_prepared' for item in evidence))

    def test_requested_close_is_expected_game_exit(self):
        result = self.run_fixture(commands=[{"kind": "close"}])
        self.assertIsNone(result["last_error"])
        events = replay(result["trace_path"], strict=True).records
        exits = [event["payload"] for event in events if event["kind"] == "game_exited"]
        self.assertEqual(exits, [{"expected": True}])
        launcher = [event['payload'] for event in events if event['kind'] == 'launcher_observation']
        self.assertTrue(launcher[0]['uia_verified'])
        actual_exit = [event['payload'] for event in events if event['kind'] == 'process_exit_verified']
        self.assertEqual(actual_exit[0]['identity'], result['game'])
        self.assertFalse(actual_exit[0]['running'])
        restored = [event['payload'] for event in events if event['kind'] == 'instrumentation_restored']
        self.assertTrue(restored[0]['verified'])
        self.assertEqual(restored[0]['deployed_binaries'], [])

    def test_close_prevents_remaining_input_capture_and_repeat_in_batch(self):
        result = self.run_fixture(commands=[
            {'kind': 'close'},
            {'kind': 'key', 'key': 'Key_A', 'evidence': 'fixture only'},
            {'kind': 'announce', 'command': 'repeat'},
            {'kind': 'capture', 'request': {'mode': 'identity'}},
        ])
        self.assertEqual(result['phase'], 'closed')
        self.assertEqual(self.key_calls, [])
        self.assertEqual(self.handled_hotkeys, [])
        self.assertFalse(self.engine.session_active)
        receipts = self.project / 'runtime' / 'sessions' / 'fixture-session' / 'receipts'
        self.assertEqual([path.name for path in receipts.glob('*.json')], ['0000.json'])

    def test_binding_command_selects_context_and_primary_keyboard_slot(self):
        bindings_dir = self.project / "bindings"
        bindings_dir.mkdir()
        (bindings_dir / "StartPreset.4.start").write_text("General\nShip\nShip\nShip\n", encoding="utf-8")
        for name, primary, secondary in (("General", "Key_A", "Key_B"), ("Ship", "Key_C", "Key_D")):
            (bindings_dir / f"{name}.4.0.binds").write_text(
                f'<Root PresetName="{name}" MajorVersion="4"><PitchUpButton>'
                f'<Secondary Device="Keyboard" Key="{secondary}"/>'
                f'<Primary Device="Keyboard" Key="{primary}"><Modifier Device="Keyboard" Key="Key_LeftShift"/></Primary>'
                '</PitchUpButton></Root>', encoding="utf-8")
        bindings = read_bindings(bindings_dir)
        result = self.run_fixture(bindings=bindings, commands=[{
            "kind": "binding", "action": "PitchUpButton", "context": "ship", "evidence": "fixture observation", "seconds": .02,
        }])
        self.assertIsNone(result["last_error"])
        self.assertEqual(self.key_calls, [("Key_C", ("Key_LeftShift",), .02)])

    def test_changed_binding_does_not_send_any_key(self):
        bindings_dir = self.project / "bindings"
        bindings_dir.mkdir()
        (bindings_dir / "StartPreset.4.start").write_text("Custom", encoding="utf-8")
        preset = bindings_dir / "Custom.4.0.binds"
        preset.write_text('<Root PresetName="Custom"><UIUp><Primary Device="Keyboard" Key="Key_A"/></UIUp></Root>', encoding="utf-8")
        bindings = read_bindings(bindings_dir)
        preset.write_text(preset.read_text(encoding="utf-8").replace("Key_A", "Key_B"), encoding="utf-8")
        self.run_fixture(bindings=bindings, commands=[{
            "kind": "binding", "action": "UIUp", "context": "general", "evidence": "fixture observation",
        }])
        self.assertEqual(self.key_calls, [])
        receipt = json.loads((self.project / "runtime" / "sessions" / "fixture-session" / "receipts" / "0000.json").read_text(encoding="utf-8"))
        self.assertFalse(receipt["success"])
        self.assertIn("설정이 변경", receipt["error"])


class ResearchExitClassificationTests(unittest.TestCase):
    def setUp(self):
        self.game = {'pid': 42, 'creation': 123, 'path': 'C:/invented-game.exe'}
        self.exited = {'identity': dict(self.game), 'status': 'exited', 'running': False,
                       'method': 'verified_handle_wait', 'handle_verified': True,
                       'signaled': True, 'exit_code': 0}

    def test_original_verified_zero_is_normal_regardless_of_request_intent(self):
        self.assertEqual(runtime_manager.research_exit_classification(self.exited, self.game), 'normal')
        for code in (1, 259, 0xc0000005, 0xffffffff):
            self.assertEqual(runtime_manager.research_exit_classification({**self.exited, 'exit_code': code}, self.game), 'abnormal')

    def test_same_original_running_handle_is_not_exit(self):
        running = {**self.exited, 'status': 'running', 'running': True, 'signaled': False, 'exit_code': None}
        self.assertEqual(runtime_manager.research_exit_classification(running, self.game), 'running')

    def test_missing_pid_lookup_or_changed_identity_cannot_prove_normal_exit(self):
        for changed in (None, {}, {**self.exited, 'identity': None},
                        {**self.exited, 'identity': {**self.game, 'pid': 99}},
                        {**self.exited, 'identity': {**self.game, 'creation': 124}},
                        {**self.exited, 'identity': {**self.game, 'path': 'C:/other.exe'}},
                        {**self.exited, 'identity': {**self.game, 'path': ''}},
                        {**self.exited, 'method': 'pid_not_found'},
                        {**self.exited, 'handle_verified': False}):
            with self.subTest(changed=changed):
                self.assertEqual(runtime_manager.research_exit_classification(changed, self.game), 'unknown')

    def test_boolean_missing_out_of_range_codes_or_contradictory_flags_are_unknown(self):
        for changed in ({'exit_code': False}, {'exit_code': True}, {'exit_code': None},
                        {'exit_code': -1}, {'exit_code': 1 << 32}, {'exit_code': '0'},
                        {'status': 'unknown'}, {'running': None}, {'running': True},
                        {'signaled': False}, {'signaled': None}, {'handle_verified': 1}):
            with self.subTest(changed=changed):
                self.assertEqual(runtime_manager.research_exit_classification({**self.exited, **changed}, self.game), 'unknown')


class StartIdleClosedGuiTests(unittest.TestCase):
    """Regression tests for idle closed access-gui shells not blocking new start() calls."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        self.active_path = self.project / 'runtime' / 'active.json'
        self.runner_id = {'pid': os.getpid(), 'creation': 12345, 'path': 'access-gui.exe'}

    def _write_active(self, **overrides):
        state = {
            'mode': 'product',
            'phase': 'closed',
            'session_id': 'prev-gui-session',
            'session_directory': str(self.project / 'runtime' / 'sessions' / 'prev-gui-session'),
            'runner': self.runner_id,
            'product_running': False,
            'owned_game_handle_retained': False,
            'updated_at': runtime_manager.now(),
            **overrides,
        }
        runtime_manager.atomic_json(self.active_path, state)

    def test_idle_closed_or_failed_gui_shell_unblocks_research_and_product_start(self):
        for prev_phase in ('closed', 'failed'):
            for start_mode in ('research', 'product'):
                with self.subTest(prev_phase=prev_phase, start_mode=start_mode):
                    self._write_active(phase=prev_phase)
                    started_configs = []
                    with patch.object(runtime_manager, 'same_process', return_value=True), \
                            patch.object(runtime_manager, 'run_worker', side_effect=started_configs.append):
                        runtime_manager.start(self.project, foreground=True, mode=start_mode)
                    self.assertEqual(len(started_configs), 1)
                    self.assertEqual(started_configs[0]['mode'], start_mode)

    def test_live_active_or_retained_worker_still_blocks_start(self):
        blocking_cases = [
            ('product_observing_blocks_research', {'phase': 'product_observing', 'product_running': True}, 'research'),
            ('retained_handle_even_if_closed_blocks_research', {'phase': 'closed', 'owned_game_handle_retained': True}, 'research'),
            ('retained_handle_even_if_closed_blocks_product', {'phase': 'closed', 'owned_game_handle_retained': True}, 'product'),
            ('product_running_even_if_failed_blocks_research', {'phase': 'failed', 'product_running': True}, 'research'),
            ('recovery_required_blocks_product', {'phase': 'product_recovery_required'}, 'product'),
            ('product_stopped_blocks_research', {'phase': 'product_stopped', 'owned_game_handle_retained': True}, 'research'),
        ]
        for name, overrides, start_mode in blocking_cases:
            with self.subTest(case=name):
                self._write_active(**overrides)
                with patch.object(runtime_manager, 'same_process', return_value=True), \
                        patch.object(runtime_manager, 'run_worker') as worker:
                    with self.assertRaises(RuntimeError):
                        runtime_manager.start(self.project, foreground=True, mode=start_mode)
                    worker.assert_not_called()

    def test_held_coordinator_lock_still_blocks_even_when_active_json_is_closed(self):
        self._write_active(phase='closed')
        lock_path = self.project / 'runtime' / 'coordinator.lock'
        with runtime_manager.FileLease(lock_path):
            with patch.object(runtime_manager, 'same_process', return_value=True), \
                    patch.object(runtime_manager, 'run_worker') as worker:
                with self.assertRaises(RuntimeError):
                    runtime_manager.start(self.project, foreground=True, mode='research')
                worker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
