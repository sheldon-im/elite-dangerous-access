from contextlib import contextmanager
import struct
import unittest
from unittest.mock import Mock, patch

from native.module_watch import ModuleWatchReads, ModuleWatchSession
from native.current_menu_probe import Limits
from native.menu_watch_probe import SavedReads
from native.ui_scheduler_registry import BUILD_ID, IMAGE_SIZE, REGISTRY_LOCKS_REQUEST
from elite_access.native_client import NativeReadError


class TraceSession:
    packet_id = 1
    module_size = 8192
    max_pipeline_reads = 16

    def __init__(self):
        self.command_id = 1
        self.calls = []
        self.groups = []
        self.mutate = None

    @contextmanager
    def pipeline_reads(self, requests):
        self.groups.append(requests)
        yield True

    def _read(self, kind, args, value):
        self.calls.append((kind, args))
        self.command_id += 1
        return self.mutate(kind, value) if self.mutate else value

    def module_read(self, *key):
        return self._read('module', key, b'm' * key[1])

    def read(self, *key):
        return self._read('read', key, b'h' * key[1])

    def object_fields(self, *key):
        return self._read('object', key, {(0, 1): b'o'})


class ModuleWatchTests(unittest.TestCase):
    def session(self):
        session = object.__new__(ModuleWatchSession)
        session.packet_id = 1
        session.pending_commands = 0
        session.game = {'pid': 7, 'creation': 9}
        session.build_id = 'b' * 64
        session.module_base = 0x140000000
        session.module_size = 8192
        session.connection_failed = False
        payload = {'pid': 7, 'creation_filetime': '9', 'build_id': 'b' * 64,
            'packet_id': 1, 'pending': True, 'validated': False,
            'mapping_validation': 'packet_observed_pages_ranges_end_pending_v3', 'module_base': hex(session.module_base),
            'module_size': 8192, 'rva': '0x100', 'address': hex(session.module_base + 256),
            'size': 4, 'bytes_hex': '01020304', 'double_read_equal': True,
            'owner_anchor_checked': False, 'main_image_mapping_verified': True,
            'atomic_snapshot': False, 'product_eligible': False, 'aba_excluded': False,
            'object_lifetime': 'unproven', 'runtime_semantics': None}
        session._exchange = Mock(return_value=payload)
        return session, payload

    def test_module_has_real_image_anchor_and_no_heap_owner(self):
        session, _ = self.session()
        self.assertEqual(session.module_read(256, 4), b'\x01\x02\x03\x04')
        self.assertEqual(session.pending_commands, 1)
        session._exchange.assert_called_once_with('module 256 4', 'native_pending_module_sample')

    def test_wrong_source_or_unvalidated_scope_rejected(self):
        changes = [('pid', 8), ('creation_filetime', '10'), ('packet_id', 2),
            ('build_id', 'c' * 64), ('pending', False), ('validated', True),
            ('mapping_validation', 'already_verified'), ('module_base', '0x150000000'),
            ('module_size', 9000), ('rva', '0x108'), ('address', '0x140000108'),
            ('size', 8), ('bytes_hex', '01'), ('double_read_equal', False),
            ('owner_anchor_checked', True), ('main_image_mapping_verified', False),
            ('atomic_snapshot', True), ('product_eligible', True), ('aba_excluded', True),
            ('runtime_semantics', 'focused'), ('object_lifetime', 'proven'),
            ('owner_address', '0x1234'), ('expected_owner', '0x5678')]
        for key, value in changes:
            with self.subTest(key=key):
                session, payload = self.session()
                payload[key] = value
                with self.assertRaises(NativeReadError):
                    session.module_read(256, 4)
                self.assertTrue(session.connection_failed)

    def test_bounds_rejected_before_delivery(self):
        for rva, size in ((-1, 4), (8192, 1), (8190, 4), (0, 0), (0, 4097), (True, 4), (0, False)):
            session, _ = self.session()
            with self.assertRaises(ValueError):
                session.module_read(rva, size)
            session._exchange.assert_not_called()
        session, _ = self.session()
        session.packet_id = None
        with self.assertRaises(ValueError):
            session.module_read(256, 4)
        session._exchange.assert_not_called()

    def test_read_rechecked_on_both_sides_of_heap(self):
        events = []
        session = Mock(child=None, closed=False, connection_failed=False)
        session.command_id = 0
        session.module_size, session.packet_id = 8192, 1
        session.module_read.side_effect = lambda *args: events.append(('module', args)) or b'abcd'
        session.read.side_effect = lambda *args: events.append(('heap', args)) or b'x'
        io = ModuleWatchReads(session, Limits(max_requests=10, max_seconds=3))
        io.module_read(0, 4)
        io.module_read(0, 4)
        io.read(100, 1, 200, 100, 1)
        io.recheck()
        self.assertEqual([kind for kind, _ in events], ['module', 'heap', 'module', 'heap', 'module'])

    def test_overlapping_or_rechecked_change_fails(self):
        session = Mock(child=None, closed=False, connection_failed=False)
        session.command_id = 0
        session.module_size, session.packet_id = 8192, 1
        session.module_read.side_effect = [b'abcd', b'xx']
        io = ModuleWatchReads(session, Limits(max_requests=10, max_seconds=3))
        io.module_read(0, 4)
        with self.assertRaisesRegex(ValueError, 'module_packet_value_changed'):
            io.module_read(1, 2)
        session.module_read.side_effect = [b'abcd', b'abce']
        io = ModuleWatchReads(session, Limits(max_requests=10, max_seconds=3))
        io.module_read(0, 4)
        with self.assertRaisesRegex(ValueError, 'module_packet_value_changed'):
            io.recheck()

    def make_recheck(self, max_requests=32):
        session = TraceSession()
        events = []
        io = ModuleWatchReads(session, Limits(max_requests=max_requests, max_seconds=3), emit=events.append)
        io.module_read(0, 4)
        io.module_read(4, 4)
        io.read(100, 1, 200, 100, 2)
        io.read(101, 1, 200, 100, 2)
        io.object_fields(300, 400, ((0, 1),))
        io.object_fields(500, 400, ((0, 1),))
        self.assertEqual(session.groups, [])
        return session, io, events

    def test_known_end_rechecks_preserve_order_counts_and_dynamic_reads(self):
        session, io, events = self.make_recheck()
        module = session.calls[:2]
        expected = [module, session.calls[2:4], session.calls[4:6], module]
        io.recheck()
        self.assertEqual(session.groups, list(map(tuple, expected)))
        self.assertEqual(session.calls[6:], [key for group in expected for key in group])
        self.assertEqual(io.count, 14)
        self.assertEqual([r['collector_command_id_expected'] for r in events if r['event'] == 'completed'],
                         list(range(2, 16)))
        self.assertEqual([r['first_command_id_expected'] for r in events if r['event'] == 'dispatched'],
                         [8, 10, 12, 14])

    def test_recheck_compares_every_byte_and_skips_later_groups_on_mismatch(self):
        for mismatch, expected_groups, expected_error in (
                ('module', 1, 'module_packet_value_changed'),
                ('read', 2, 'packet_value_changed'),
                ('object', 3, 'packet_object_changed'),
                ('module_after', 4, 'module_packet_value_changed')):
            with self.subTest(mismatch=mismatch):
                session, io, events = self.make_recheck()
                def mutate(kind, value):
                    if kind == mismatch == 'object':
                        return {(0, 1): b'x'}
                    if kind == mismatch or mismatch == 'module_after' and len(session.groups) == 4:
                        return b'x' * len(value)
                    return value
                session.mutate = mutate
                with self.assertRaisesRegex(ValueError, expected_error):
                    io.recheck()
                self.assertEqual(len(session.groups), expected_groups)
                self.assertEqual(events[-1]['event'], 'failed')

    def registry_recheck(self, *, phase='registry_collection', build=BUILD_ID, overlap=False):
        session = TraceSession()
        session.module_size, session.build_id = IMAGE_SIZE, build
        events = []
        io = ModuleWatchReads(session, Limits(max_requests=16, max_seconds=3), emit=events.append)
        rva, size = REGISTRY_LOCKS_REQUEST
        raw = bytes(size)
        session.module_read = lambda *key: session._read('module', key, raw[:key[1]])
        io.phase = phase
        io.module_read(rva, size)
        if overlap:
            # Even a second role that overlaps only the zero slow lock keeps
            # this request on the exact-byte path.
            io.module_read(rva + 4, 4)
        io.read(100, 1, 200, 100, 1)
        return session, io, events

    def test_registered_ui_recheck_accepts_fast_readers_and_keeps_original_module_sample(self):
        session, io, events = self.registry_recheck()
        updates = iter((1, 0x0fffffff))
        session.mutate = lambda kind, value: struct.pack('<2I', next(updates), 0) if kind == 'module' else value
        io.recheck(_registered_ui_scheduler=True)
        self.assertEqual(io.registry_reader_count_changes, 2)
        self.assertEqual(io.modules, {REGISTRY_LOCKS_REQUEST: bytes(8)})
        self.assertEqual([row['kind'] for row in events if row['phase'] == 'end_recheck' and
                          row['event'] == 'completed'], ['module', 'read', 'module'])

    def test_registry_recheck_keeps_writer_slow_lock_unscoped_and_overlap_changes_exact(self):
        for phase, build, overlap, registered, fast, slow in (
                ('registry_collection', BUILD_ID, False, True, 0x10000000, 0),
                ('registry_collection', BUILD_ID, False, True, 0, 1),
                ('registry_collection', BUILD_ID, False, False, 1, 0),
                ('registry_collection', 'b' * 64, False, True, 1, 0),
                ('discovery', BUILD_ID, False, True, 1, 0),
                ('registry_collection', BUILD_ID, True, True, 1, 0)):
            with self.subTest(phase=phase, build=build, overlap=overlap, registered=registered, fast=fast, slow=slow):
                session, io, events = self.registry_recheck(phase=phase, build=build, overlap=overlap)
                session.mutate = lambda kind, value: struct.pack('<2I', fast, slow)[:len(value)] if kind == 'module' else value
                with self.assertRaisesRegex(ValueError, 'module_packet_value_changed'):
                    io.recheck(_registered_ui_scheduler=registered)
                self.assertEqual(io.registry_reader_count_changes, 0)
                self.assertEqual(events[-1]['event'], 'failed')

    def test_recheck_does_not_dispatch_above_budget_or_after_timeout(self):
        session, io, events = self.make_recheck(max_requests=9)
        with self.assertRaisesRegex(ValueError, 'request_budget_exceeded'):
            io.recheck()
        self.assertEqual([len(group) for group in session.groups], [2])
        self.assertEqual(len(session.calls), 9)
        self.assertEqual(events[-1]['event'], 'failed')

        session, io, _ = self.make_recheck()
        io.started -= 4
        with self.assertRaisesRegex(ValueError, 'module_read_deadline_exceeded'):
            io.recheck()
        self.assertEqual(session.groups, [])
        self.assertEqual(len(session.calls), 6)

    def test_cache_hits_validate_type_time_and_packet_before_returning_bytes(self):
        for mode in ('boolean_rva', 'boolean_size', 'elapsed', 'packet_ended', 'new_packet'):
            with self.subTest(mode=mode):
                session = Mock(module_size=8192, packet_id=1, command_id=0,
                               effective_max_read_size=4096,
                               child=None, closed=False, connection_failed=False)
                session.module_read.return_value = b'abcd'
                io = ModuleWatchReads(session, Limits(max_requests=10, max_seconds=3))
                io.module_read(0, 4)
                if mode == 'elapsed':
                    io.started -= 4
                elif mode == 'packet_ended':
                    session.packet_id = None
                elif mode == 'new_packet':
                    session.packet_id = 10
                with self.assertRaises(ValueError):
                    io.module_read(False if mode == 'boolean_rva' else 0,
                                   True if mode == 'boolean_size' else 4)
                self.assertEqual(session.module_read.call_count, 1)

    def test_cache_never_returns_after_close_connection_failure_or_child_exit(self):
        for flag in ('closed', 'connection_failed', 'child_exited'):
            with self.subTest(flag=flag):
                session = Mock(module_size=8192, packet_id=1, command_id=0,
                               effective_max_read_size=4096,
                               child=None, closed=False, connection_failed=False)
                session.module_read.return_value = b'abcd'
                io = ModuleWatchReads(session, Limits(max_requests=10, max_seconds=3))
                io.module_read(0, 4)
                if flag == 'child_exited':
                    session.child = Mock()
                    session.child.poll.return_value = 2
                else:
                    setattr(session, flag, True)
                with self.assertRaises(NativeReadError):
                    io.module_read(0, 4)
                self.assertEqual(session.module_read.call_count, 1)

    def test_validate_module_request_non_int_max_read_falls_back_and_valid_int_applies(self):
        from native.module_watch import _validate_module_request

        non_int_session = Mock(module_size=131072, packet_id=1, closed=False, connection_failed=False, child=None)
        _validate_module_request(non_int_session, 0, 4096)
        with self.assertRaises(ValueError):
            _validate_module_request(non_int_session, 0, 4097)

        large_session = Mock(module_size=131072, packet_id=1, closed=False, connection_failed=False, child=None,
                             effective_max_read_size=65536)
        _validate_module_request(large_session, 0, 65536)
        with self.assertRaises(ValueError):
            _validate_module_request(large_session, 0, 65537)


class ModuleReplayTests(unittest.TestCase):
    def records(self):
        from native.test_menu_watch_probe import SavedArtifactTests, BUILD_ID
        game, rows = SavedArtifactTests().packet_records()
        rows[0]['payload'].update(module_base='0x140000000', module_size=8192,
                                 identity_scope='disk_file_and_remote_pe_headers')
        common = {key: rows[2]['payload'][key] for key in
                  ('pid', 'creation_filetime', 'build_id', 'packet_id', 'pending', 'validated',
                   'mapping_validation', 'atomic_snapshot')}
        module = {'schema': 1, 'source': 'native', 'kind': 'native_pending_module_sample',
            'payload': {**common, 'command_id': 3, 'module_base': '0x140000000', 'module_size': 8192,
                'address': '0x140000100', 'rva': '0x100', 'size': 4, 'bytes_hex': '01020304',
                'double_read_equal': True, 'owner_anchor_checked': False,
                'main_image_mapping_verified': True, 'product_eligible': False,
                'aba_excluded': False, 'object_lifetime': 'unproven', 'runtime_semantics': None}}
        rows[3] = module
        rows.insert(1, {'schema': 1, 'source': 'native', 'kind': 'native_server_ready',
                        'payload': {'module_packet_reads': True}})
        return game, rows, BUILD_ID

    def test_validated_module_and_heap_are_replayed_separately(self):
        game, rows, build = self.records()
        saved = SavedReads(rows, game, build)
        self.assertEqual(saved.module_read(0x100, 4), b'\x01\x02\x03\x04')
        self.assertEqual(saved.module_read(0x101, 2), b'\x02\x03')
        self.assertEqual(saved.get(0x100, 4), b'\x01\x02\x03\x04')
        with self.assertRaises(ValueError):
            saved.module_read(0x200, 4)

    def test_wrong_image_anchor_capability_scope_and_bytes_are_rejected(self):
        mutations = [('module_base', '0x150000000'), ('module_size', 8193), ('rva', '0x101'),
            ('address', '0x140000200'), ('size', 3), ('double_read_equal', False),
            ('main_image_mapping_verified', False), ('owner_anchor_checked', True),
            ('product_eligible', True), ('aba_excluded', True), ('object_lifetime', 'proven'),
            ('owner_address', '0x200'), ('expected_owner', '0x140000000'), ('packet_id', 5)]
        for key, value in mutations:
            with self.subTest(key=key):
                game, rows, build = self.records()
                rows[4]['payload'][key] = value
                with self.assertRaises(ValueError):
                    SavedReads(rows, game, build)
        for mutation in ('greeting', 'identity', 'unfinished', 'failed_end'):
            with self.subTest(mutation=mutation):
                game, rows, build = self.records()
                if mutation == 'greeting':
                    rows[1]['payload']['module_packet_reads'] = False
                elif mutation == 'identity':
                    rows[0]['payload'].pop('identity_scope')
                elif mutation == 'unfinished':
                    rows.pop()
                else:
                    rows[-1]['payload']['validated'] = False
                with self.assertRaises(ValueError):
                    SavedReads(rows, game, build)

    def test_heap_sample_does_not_impersonate_module_source(self):
        game, rows, build = self.records()
        rows[3]['payload'].update(address='0x140000200', expected_owner='0x140000000')
        saved = SavedReads(rows, game, build)
        self.assertEqual(saved.get(0x140000200, 4), b'\x01\x02\x03\x04')
        with self.assertRaisesRegex(ValueError, 'source_required_bytes_missing'):
            saved.module_read(0x200, 4)


if __name__ == '__main__':
    unittest.main()
