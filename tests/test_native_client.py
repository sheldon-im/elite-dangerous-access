"""Actual adapter/collector integration against an owned fixture, never the game."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from elite_access import native_client
from elite_access.native_client import NativeReadError, NativeReadSession
from elite_access.windows import process_identity


BINARY = Path(__file__).resolve().parents[1] / 'native' / 'build' / 'elite-native-collector.exe'
TEXT = b'EliteAccessOwnProcessFixture'


class NativeReadSessionCloseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name)
        binary = path / 'fixture.exe'
        binary.write_bytes(b'not executable; used only by a fake Popen')
        self.reader = NativeReadSession(binary, {'pid': 42, 'path': str(binary), 'creation': 1}, 'a' * 64,
                                        output=path / 'native.jsonl', timeout=1)
        self.running = True
        self.stdin, self.stdout = Mock(closed=False), Mock(closed=False)
        self.child = SimpleNamespace(stdin=self.stdin, stdout=self.stdout, poll=Mock(side_effect=lambda: None if self.running else 0),
                                     wait=Mock(side_effect=self.wait), terminate=Mock())
        self.reader.child = self.child
        self.reader.identity = {'pid': 999, 'creation': 2, 'path': str(binary)}
        self.reader.log, self.reader.errors = io.StringIO(), io.BytesIO()
        self.reader.reader_thread = Mock()
        self.reader.reader_thread.is_alive.return_value = False

    def wait(self, timeout):
        if self.running:
            raise subprocess.TimeoutExpired('fixture collector', timeout)
        return 0

    def test_unconfirmed_live_child_does_not_close_a_blocked_read_pipe(self):
        with patch.object(native_client, 'same_process', return_value=False):
            with self.assertRaisesRegex(NativeReadError, '^collector_ownership_unconfirmed$'):
                self.reader.close()
        self.child.terminate.assert_not_called()
        self.stdout.close.assert_not_called()
        self.stdin.close.assert_not_called()
        self.assertIs(self.reader.child, self.child)
        self.assertTrue(self.reader.log.closed)
        self.assertTrue(self.reader.errors.closed)

    def test_termination_timeout_is_bounded_and_preserves_handle_for_retry(self):
        with patch.object(native_client, 'same_process', return_value=True):
            with self.assertRaisesRegex(NativeReadError, '^collector_termination_timeout$'):
                self.reader.close()
        self.child.terminate.assert_called_once()
        self.assertEqual([call.kwargs['timeout'] for call in self.child.wait.call_args_list], [3, 3])
        self.stdout.close.assert_not_called()
        self.running = False
        self.reader.close()
        self.assertIsNone(self.reader.child)
        self.stdout.close.assert_called_once()

    def test_verified_termination_releases_streams_after_reader_exits(self):
        self.child.terminate.side_effect = lambda: setattr(self, 'running', False)
        with patch.object(native_client, 'same_process', return_value=True):
            self.reader.close()
        self.child.terminate.assert_called_once()
        self.reader.reader_thread.join.assert_called_once_with(1)
        self.stdout.close.assert_called_once()
        self.assertIsNone(self.reader.child)

    def test_live_reader_thread_does_not_get_stdout_closed_underneath_it(self):
        self.running = False
        self.reader.reader_thread.is_alive.return_value = True
        with self.assertRaisesRegex(NativeReadError, '^collector_reader_still_running$'):
            self.reader.close()
        self.stdout.close.assert_not_called()
        self.reader.reader_thread.is_alive.return_value = False
        self.reader.close()
        self.stdout.close.assert_called_once()

    def test_invalid_timeouts_are_rejected_before_process_start(self):
        for timeout in (0, -1, float('nan'), float('inf'), 61):
            with self.assertRaises(ValueError):
                NativeReadSession(self.reader.binary, self.reader.game, self.reader.build_id,
                                  output=self.reader.output, timeout=timeout)

    def test_timed_out_connection_does_not_queue_additional_requests(self):
        self.reader.timeout = .001
        with self.assertRaisesRegex(NativeReadError, '^collector_timeout$'):
            self.reader.read(4096, 1, 8192, 4096, 4096)
        with self.assertRaisesRegex(NativeReadError, '^collector_connection_failed$'):
            self.reader.read(4096, 1, 8192, 4096, 4096)
        self.stdin.write.assert_called_once()

    def test_pump_accepts_large_batch_lines_up_to_cap_and_rejects_oversized(self):
        cap = native_client._MAX_COLLECTOR_LINE_CHARS
        self.assertEqual(cap, 1048576)
        large_line = ('{"schema":1,"source":"native","kind":"native_pending_batch_sample","payload":{"hex":"'
                      + 'ab' * 131072 + '"}}\n')
        self.assertGreater(len(large_line), 131072)
        self.assertLess(len(large_line), cap)
        exact_cap = 'x' * (cap - 1) + '\n'
        self.assertEqual(len(exact_cap), cap)
        self.reader.child = SimpleNamespace(stdout=io.StringIO(large_line + exact_cap))
        self.reader._pump()
        self.assertEqual(self.reader.messages.get_nowait(), large_line)
        self.assertEqual(self.reader.messages.get_nowait(), exact_cap)
        self.assertIsNone(self.reader.messages.get_nowait())

        oversized = 'x' * cap + '\n'
        self.reader.messages = native_client.queue.Queue()
        self.reader.child = SimpleNamespace(stdout=io.StringIO(oversized))
        self.reader._pump()
        error = self.reader.messages.get_nowait()
        self.assertIsInstance(error, NativeReadError)
        self.assertEqual(str(error), 'collector_line_invalid')
        self.assertIsNone(self.reader.messages.get_nowait())

    def test_metrics_flag_controls_cli_argument_and_captures_server_greeting(self):
        with self.assertRaises(TypeError):
            NativeReadSession(self.reader.binary, self.reader.game, self.reader.build_id, metrics='no')

        for metrics_enabled in (True, False):
            with self.subTest(metrics=metrics_enabled):
                session = NativeReadSession(
                    self.reader.binary, self.reader.game, self.reader.build_id,
                    output=None, timeout=1, metrics=metrics_enabled,
                )
                identity_row = json.dumps({
                    'schema': 1, 'source': 'native', 'kind': 'native_identity',
                    'payload': {'pid': 42, 'creation_filetime': '1', 'image_sha256': 'a' * 64, 'module_base': '0x140000000'},
                }) + '\n'
                ready_payload = {'packet_protocol': 1, 'packet_discard': True, 'read_batch_protocol': 1}
                ready_row = json.dumps({
                    'schema': 1, 'source': 'native', 'kind': 'native_server_ready',
                    'payload': ready_payload,
                }) + '\n'
                fake_child = SimpleNamespace(
                    pid=777, stdin=io.StringIO(), stdout=io.StringIO(identity_row + ready_row),
                    poll=Mock(return_value=0), wait=Mock(return_value=0), terminate=Mock(),
                )
                with patch.object(native_client, 'same_process', return_value=True), \
                     patch.object(native_client, 'process_identity', return_value={'pid': 777, 'creation': 9}), \
                     patch.object(native_client.subprocess, 'Popen', return_value=fake_child) as popen:
                    with session:
                        self.assertEqual(session.server_greeting, ready_payload)
                launched_cmd = popen.call_args.args[0]
                self.assertEqual('--metrics' in launched_cmd, metrics_enabled)

    def test_effective_read_and_span_limits_follow_server_greeting(self):
        self.assertEqual(self.reader.effective_max_read_size, 4096)
        self.assertEqual(self.reader.effective_max_owner_span, 1048576)
        with self.assertRaises(ValueError):
            self.reader.read(4096, 65536, 8192, 4096, 67108864)

        for bad in (None, 'bad', {'max_read_size': True, 'max_owner_span': 0}, {'max_read_size': -5, 'max_owner_span': '1024'}):
            self.reader.server_greeting = bad
            self.assertEqual(self.reader.effective_max_read_size, 4096)
            self.assertEqual(self.reader.effective_max_owner_span, 1048576)

        self.reader.server_greeting = {'max_read_size': 1024, 'max_owner_span': 512}
        self.assertEqual(self.reader.effective_max_read_size, 4096)
        self.assertEqual(self.reader.effective_max_owner_span, 1048576)

        self.reader.server_greeting = {'max_read_size': 131072, 'max_owner_span': 134217728}
        self.assertEqual(self.reader.effective_max_read_size, 65536)
        self.assertEqual(self.reader.effective_max_owner_span, 67108864)

        self.reader.server_greeting = {'max_read_size': 65536, 'max_owner_span': 67108864}
        self.assertEqual(self.reader.effective_max_read_size, 65536)
        self.assertEqual(self.reader.effective_max_owner_span, 67108864)
        payload = b'Z' * 65536
        self.reader.messages.put(json.dumps({
            'schema': 1,
            'source': 'native',
            'kind': 'native_sample',
            'payload': {
                'command_id': 1,
                'pid': 42,
                'creation_filetime': '1',
                'build_id': 'a' * 64,
                'address': '0x1000',
                'size': 65536,
                'double_read_equal': True,
                'owner_anchor_checked': True,
                'bytes_hex': payload.hex(),
            },
        }) + '\n')
        self.assertEqual(self.reader.read(4096, 65536, 8192, 4096, 67108864), payload)
        self.stdin.write.assert_called_once_with('read 4096 65536 8192 4096 67108864\n')


@unittest.skipUnless(os.name == 'nt' and BINARY.is_file(), 'build the Windows native collector first')
class NativeReadSessionIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.fixture = subprocess.Popen(
            [str(BINARY), '--fixture'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding='utf-8',
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.addCleanup(self.stop_fixture)
        first = json.loads(self.fixture.stdout.readline())
        self.assertEqual(first['kind'], 'fixture_ready')
        self.ready = first['payload']
        self.game = process_identity(self.fixture.pid)
        self.assertIsNotNone(self.game)
        self.assertEqual(str(self.game['creation']), self.ready['creation_filetime'])
        self.build_id = hashlib.sha256(BINARY.read_bytes()).hexdigest()
        self.output = Path(self.temp.name) / 'native.jsonl'
        self.address = int(self.ready['address'], 0)
        self.slot = int(self.ready['owner_address'], 0)

    def stop_fixture(self):
        if self.fixture.poll() is None:
            self.fixture.communicate('exit\n', timeout=5)
        else:
            self.fixture.communicate(timeout=5)

    def session(self, observer=None):
        return NativeReadSession(BINARY, self.game, self.build_id, output=self.output,
                                 observer=observer, timeout=5)

    def read(self, reader):
        return reader.read(self.address, len(TEXT), self.slot, self.address, 4096)

    def records(self):
        return [json.loads(line) for line in self.output.read_text(encoding='utf-8').splitlines()]

    def test_reads_recover_from_read_error_and_reject_changed_owner(self):
        observed = []
        with self.session(observed.append) as reader:
            self.assertEqual(self.read(reader), TEXT)
            with self.assertRaisesRegex(NativeReadError, '^range_not_readable$'):
                reader.read(int(self.ready['guard_address'], 0), 1, self.slot, self.address, 8192)
            self.assertEqual(self.read(reader), TEXT)
            self.fixture.stdin.write('invalidate\n')
            self.fixture.stdin.flush()
            self.assertEqual(json.loads(self.fixture.stdout.readline())['kind'], 'fixture_invalidated')
            with self.assertRaisesRegex(NativeReadError, '^owner_anchor_mismatch$'):
                self.read(reader)
            self.assertIsNone(reader.child.poll())
            self.assertEqual(reader.command_id, 4)
        rows = self.records()
        self.assertEqual([row['kind'] for row in rows[:2]], ['native_identity', 'native_server_ready'])
        responses = [row for row in rows if 'command_id' in row['payload']]
        self.assertEqual([row['payload']['command_id'] for row in responses], [1, 2, 3, 4])
        self.assertEqual(rows[-2]['kind'], 'native_server_stopped')
        self.assertEqual(rows[-1]['kind'], 'native_metrics')
        self.assertEqual(rows[-1]['payload']['sha256']['calls'], 1)
        self.assertEqual(len(observed), 6)
        self.assertIsNone(self.fixture.poll())

    def test_input_eof_stops_collector_preserves_trace_and_leaves_fixture_alive(self):
        with self.session() as reader:
            self.assertEqual(self.read(reader), TEXT)
            child = reader.child
            child.stdin.close()
            self.assertEqual(child.wait(timeout=5), 0)
            with self.assertRaisesRegex(NativeReadError, '^collector_not_running$'):
                self.read(reader)
        rows = self.records()
        self.assertEqual(rows[-2]['kind'], 'native_server_stopped')
        self.assertEqual(rows[-2]['payload']['commands'], 1)
        self.assertEqual(rows[-1]['payload']['sha256']['calls'], 1)
        self.assertIsNone(self.fixture.poll())

    def test_binary_default_and_text_env_override_produce_matching_bytes_and_logs(self):
        with self.session() as reader:
            self.assertTrue(reader.supports_binary)
            self.assertTrue(reader.binary_active)
            self.assertEqual(self.read(reader), TEXT)
        bin_rows = self.records()
        self.assertEqual(bin_rows[-2]['kind'], 'native_server_stopped')
        self.assertEqual(bin_rows[-1]['kind'], 'native_metrics')
        sample_bin = next(r for r in bin_rows if r['kind'] == 'native_sample')
        self.assertEqual(bytes.fromhex(sample_bin['payload']['bytes_hex']), TEXT)
        self.assertIsInstance(sample_bin['qpc_ns'], int)
        self.assertIsInstance(sample_bin['payload']['capture_window_ns'], int)

        prev_env = os.environ.get('ELITE_ACCESS_COLLECTOR_TEXT')
        os.environ['ELITE_ACCESS_COLLECTOR_TEXT'] = '1'
        try:
            text_out = Path(self.temp.name) / 'native-text.jsonl'
            with NativeReadSession(BINARY, self.game, self.build_id, output=text_out, timeout=5) as reader:
                self.assertFalse(reader.binary_active)
                self.assertEqual(self.read(reader), TEXT)
            text_rows = [json.loads(line) for line in text_out.read_text(encoding='utf-8').splitlines()]
            sample_txt = next(r for r in text_rows if r['kind'] == 'native_sample')
            self.assertEqual(sample_txt['payload']['bytes_hex'], sample_bin['payload']['bytes_hex'])
        finally:
            if prev_env is None:
                os.environ.pop('ELITE_ACCESS_COLLECTOR_TEXT', None)
            else:
                os.environ['ELITE_ACCESS_COLLECTOR_TEXT'] = prev_env


if __name__ == '__main__':
    unittest.main()
