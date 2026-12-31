"""Offline unit tests for native.collector.packet_session primitives."""
from __future__ import annotations

import struct
import unittest
from unittest.mock import Mock

from elite_access.native_client import NativeReadError
from native.collector import (
    BatchWatchSession,
    Limits,
    PacketAnchorChanged,
    PacketReads,
    WatchReads,
    exec_read_batch_optional,
    identity_key,
    number,
    pack_module_batch_groups,
    pack_read_batch_groups,
    resolve_batch_limits,
)
from native.collector.packet_session import _is_noop_emit, _noop_emit


class _FakeSession:
    def __init__(self, *, supports_read_batch: bool = False):
        self.command_id = 0
        self.supports_read_batch = supports_read_batch
        self.max_read_batch_items = 64
        self.max_read_batch_bytes = 32768
        self.max_read_batch_line_chars = 3960
        self.calls: list[tuple] = []
        self.data: dict[tuple[int, int, int, int, int], bytes] = {}

    def read(self, *key):
        self.command_id += 1
        self.calls.append(('read', key))
        return self.data[key]

    def read_batch(self, keys):
        self.command_id += 1
        self.calls.append(('read_batch', tuple(keys)))
        return tuple(self.data[k] for k in keys)


class PacketSessionPrimitiveTests(unittest.TestCase):
    def test_number_and_identity_key_validation(self):
        self.assertEqual(number('0x20'), 32)
        self.assertEqual(number(17), 17)
        for bad in (True, False, None, 1.5, []):
            with self.assertRaises(ValueError):
                number(bad)
        ident = {'pid': 42, 'creation': 99, 'path': r'C:\Game\EliteDangerous64.exe'}
        pid, creation, path_norm = identity_key(ident)
        self.assertEqual((pid, creation), (42, 99))
        self.assertTrue(path_norm.endswith('elitedangerous64.exe'))
        with self.assertRaises(ValueError):
            identity_key({'pid': 0, 'creation': 99, 'path': r'C:\Game\Elite.exe'})

    def test_limits_validation_and_noop_emit(self):
        Limits().validate()
        with self.assertRaises(ValueError):
            Limits(max_requests=1).validate()
        self.assertTrue(_is_noop_emit(None))
        self.assertTrue(_is_noop_emit(_noop_emit))
        self.assertTrue(_is_noop_emit(lambda _r: None))
        events = []
        self.assertFalse(_is_noop_emit(events.append))

    def test_watch_reads_dedupes_discovery_and_rechecks_all_keys(self):
        sess = _FakeSession(supports_read_batch=False)
        k1 = (0x1000, 4, 0x900, 0x1000, 64)
        k2 = (0x1004, 4, 0x900, 0x1000, 64)
        sess.data = {k1: b'abcd', k2: b'efgh'}
        io = WatchReads(sess, Limits(max_requests=64, max_seconds=5))
        self.assertEqual(io.read(*k1), b'abcd')
        self.assertEqual(io.read(*k1), b'abcd')  # cached in discovery
        self.assertEqual(io.read(*k2), b'efgh')
        self.assertEqual(len(sess.calls), 2)
        io.recheck()
        self.assertEqual(len(sess.calls), 4)
        # Mutating during recheck fails closed.
        sess.data[k1] = b'XXXX'
        with self.assertRaisesRegex(ValueError, 'packet_value_changed'):
            io.recheck()

    def test_packet_reads_read_many_batches_and_enforces_budget(self):
        sess = _FakeSession(supports_read_batch=True)
        keys = [(0x2000 + i * 8, 8, 0x1900, 0x2000, 128) for i in range(4)]
        for i, k in enumerate(keys):
            sess.data[k] = struct.pack('<Q', i + 1)
        io = PacketReads(sess, Limits(max_requests=64, max_seconds=5))
        out = io.read_many(keys)
        self.assertEqual([struct.unpack('<Q', v)[0] for v in out], [1, 2, 3, 4])
        self.assertEqual([c[0] for c in sess.calls], ['read_batch'])

        tiny = PacketReads(sess, Limits(max_requests=0, max_seconds=5))
        with self.assertRaisesRegex(ValueError, 'request_budget_exceeded'):
            tiny.read(*keys[0])

    def test_packet_anchor_changed_is_native_read_error(self):
        err = PacketAnchorChanged(7, 'owner_anchor_mismatch')
        self.assertIsInstance(err, NativeReadError)
        self.assertEqual(err.packet_id, 7)
        self.assertEqual(err.reason, 'owner_anchor_mismatch')

    def test_batch_watch_session_capabilities_and_line_bounds(self):
        sess = object.__new__(BatchWatchSession)
        sess.packet_id = 3
        sess.module_greeting = {
            'read_batch_protocol': 1,
            'packet_discard': True,
            'packet_fast_mode': True,
            'vtable_scan_protocol': 1,
            'vtable_scan_resume': True,
            'max_read_size': 65536,
            'max_owner_span': 4194304,
            'max_batch_bytes': 131072,
        }
        self.assertTrue(sess.supports_read_batch)
        self.assertTrue(sess.supports_packet_discard)
        self.assertTrue(sess.supports_fast_packet)
        self.assertTrue(sess.supports_vtable_scan_resume)
        self.assertEqual(sess.effective_max_read_size, 65536)
        self.assertEqual(sess.effective_max_owner_span, 4194304)
        self.assertEqual(sess.effective_max_batch_bytes, 131072)
        self.assertEqual(sess._read_line(0x1000, 8, 0x900, 0x1000, 64), 'read 4096 8 2304 4096 64')
        with self.assertRaisesRegex(ValueError, 'watch_read_invalid'):
            sess._read_line(0x1000, 0, 0x900, 0x1000, 64)

    def test_batch_watch_session_inherits_server_greeting_when_module_greeting_absent(self):
        sess = object.__new__(BatchWatchSession)
        sess.server_greeting = {
            'read_batch_protocol': 1,
            'max_read_size': 65536,
            'max_owner_span': 67108864,
            'max_batch_bytes': 262144,
        }
        self.assertTrue(sess.supports_read_batch)
        self.assertEqual(sess.effective_max_read_size, 65536)
        self.assertEqual(sess.effective_max_owner_span, 67108864)
        self.assertEqual(sess.effective_max_batch_bytes, 262144)

        sess.module_greeting = {
            'read_batch_protocol': 0,
            'max_read_size': 16384,
            'max_owner_span': 2097152,
            'max_batch_bytes': 65536,
        }
        self.assertFalse(sess.supports_read_batch)
        self.assertEqual(sess.effective_max_read_size, 16384)
        self.assertEqual(sess.effective_max_owner_span, 2097152)
        self.assertEqual(sess.effective_max_batch_bytes, 65536)

    def test_packet_reads_read_many_unlocks_256k_and_honors_32k_mock_and_line_caps(self):
        # 1. 256 KiB unlocked when effective_max_batch_bytes=262144
        sess_256k = _FakeSession(supports_read_batch=True)
        sess_256k.effective_max_batch_bytes = 262144
        big_keys = [(0x100000 + i * 32768, 32768, 0x90000, 0x100000, 262144) for i in range(8)]
        for i, k in enumerate(big_keys):
            sess_256k.data[k] = bytes([i]) * 32768
        io_256k = PacketReads(sess_256k, Limits(max_requests=64, max_seconds=5))
        out_256k = io_256k.read_many(big_keys)
        self.assertEqual(len(out_256k), 8)
        self.assertEqual([c[0] for c in sess_256k.calls], ['read_batch'])
        self.assertEqual(len(sess_256k.calls[0][1]), 8)

        # 2. Legacy/mock session capped at 32768 splits 4 x 16 KiB into two 32 KiB batches
        sess_32k = _FakeSession(supports_read_batch=True)
        sess_32k.effective_max_batch_bytes = 32768
        med_keys = [(0x200000 + i * 16384, 16384, 0x190000, 0x200000, 65536) for i in range(4)]
        for i, k in enumerate(med_keys):
            sess_32k.data[k] = bytes([i]) * 16384
        io_32k = PacketReads(sess_32k, Limits(max_requests=64, max_seconds=5))
        out_32k = io_32k.read_many(med_keys)
        self.assertEqual(len(out_32k), 4)
        self.assertEqual([len(c[1]) for c in sess_32k.calls], [2, 2])

        # 3. 3960-char wire line cap splits long-hex requests even within 64-item and 256 KiB limits
        sess_line = _FakeSession(supports_read_batch=True)
        sess_line.effective_max_batch_bytes = 262144
        long_keys = [
            (0x1000000000000000 + i * 64, 8, 0x2000000000000000, 0x1000000000000000, 0x1000000)
            for i in range(64)
        ]
        for k in long_keys:
            sess_line.data[k] = b'12345678'
        io_line = PacketReads(sess_line, Limits(max_requests=64, max_seconds=5))
        out_line = io_line.read_many(long_keys)
        self.assertEqual(len(out_line), 64)
        self.assertGreaterEqual(len(sess_line.calls), 2)
        for kind, arg in sess_line.calls:
            if kind == 'read_batch':
                wire = 'read_batch ' + ' '.join(
                    f'{a:#x}:{sz}:{oslot:#x}:{eown:#x}:{sp:#x}' for a, sz, oslot, eown, sp in arg
                )
                self.assertLessEqual(len(wire), 3960)

    def test_resolve_batch_limits_and_pack_module_groups(self):
        class _BadAttrs:
            max_read_batch_items = True
            effective_max_batch_bytes = 999999
            max_read_batch_line_chars = 10

        self.assertEqual(resolve_batch_limits(_BadAttrs()), (64, 262144, 128))
        self.assertEqual(resolve_batch_limits(None), (64, 32768, 3960))
        mod_reqs = [(0x100000 + i * 16, 16) for i in range(100)]
        mod_groups = pack_module_batch_groups(mod_reqs, max_items=64, max_batch_bytes=262144, max_line_chars=3960)
        self.assertEqual([len(g) for g in mod_groups], [64, 36])
        read_groups = pack_read_batch_groups([], max_items=64, max_batch_bytes=262144, max_line_chars=3960)
        self.assertEqual(read_groups, [])

    def test_exec_read_batch_optional_fatal_vs_per_item_fallback(self):
        k1 = (0x1000, 4, 0x900, 0x1000, 64)
        k2 = (0x1004, 4, 0x900, 0x1000, 64)
        k3 = (0x1008, 4, 0x900, 0x1000, 64)

        class _FallbackSess:
            supports_read_batch = True
            packet_id = 1
            connection_failed = False

            def __init__(self, fail_mode: str) -> None:
                self.fail_mode = fail_mode
                self.reads: list[tuple] = []

            def read_batch(self, _reqs):
                if self.fail_mode == 'fatal_anchor':
                    self.packet_id = None
                    raise PacketAnchorChanged(1, 'owner_anchor_mismatch')
                if self.fail_mode == 'fatal_conn':
                    self.connection_failed = True
                    raise NativeReadError('collector_connection_failed')
                if self.fail_mode == 'soft_anchor':
                    raise PacketAnchorChanged(1, 'soft_retry')
                raise NativeReadError('range_not_readable')

            def read(self, *req):
                self.reads.append(req)
                if req == k2:
                    raise NativeReadError('range_not_readable')
                return b'ABCD'

        # Non-fatal batch failure retries per item and keeps healthy siblings
        soft_sess = _FallbackSess('soft_err')
        self.assertEqual(exec_read_batch_optional(soft_sess, [k1, k2, k3]), [b'ABCD', None, b'ABCD'])
        self.assertEqual(soft_sess.reads, [k1, k2, k3])

        # Non-fatal PacketAnchorChanged while packet_id remains active also retries per item
        soft_anchor = _FallbackSess('soft_anchor')
        self.assertEqual(exec_read_batch_optional(soft_anchor, [k1, k2]), [b'ABCD', None])

        # Fatal PacketAnchorChanged (packet_id cleared) propagates immediately
        fatal_anchor = _FallbackSess('fatal_anchor')
        with self.assertRaises(PacketAnchorChanged):
            exec_read_batch_optional(fatal_anchor, [k1, k2])
        self.assertEqual(fatal_anchor.reads, [])

        # Fatal connection_failed propagates immediately
        fatal_conn = _FallbackSess('fatal_conn')
        with self.assertRaises(NativeReadError):
            exec_read_batch_optional(fatal_conn, [k1, k2])
        self.assertEqual(fatal_conn.reads, [])

    def test_phase2_capabilities_and_builders(self):
        sess = object.__new__(BatchWatchSession)
        sess.packet_id = 3
        sess._packet_fast_mode = True
        sess.module_greeting = {
            'binary_protocol': 1,
            'chase_protocol': 1,
            'walk_list_protocol': 1,
            'bundle_protocol': 1,
            'max_read_size': 65536,
            'max_owner_span': 67108864,
            'max_batch_bytes': 262144,
        }
        self.assertTrue(sess.supports_binary)
        self.assertTrue(sess.supports_chase)
        self.assertTrue(sess.supports_walk_list)
        self.assertTrue(sess.supports_bundle)

        flags, body, j_op, binds = sess._build_chase_op(
            {
                'start_kind': 'heap',
                'start_addr': 0x1000,
                'owner_slot': 0x900,
                'expected_owner': 0x1000,
                'span': 64,
                'max_hops': 4,
                'double_read': False,
                'steps': [{'next_off': 0xFFFFFFFF, 'span': 64, 'captures': [(0, 16)]}],
            },
            binary_mode=True,
        )
        self.assertTrue(flags & 0x0004)  # FLAG_SINGLE_READ
        self.assertEqual(binds, [])
        self.assertEqual(j_op['max_hops'], 4)
        self.assertGreater(len(body), 0)

        with self.assertRaisesRegex(ValueError, 'chase_capture_invalid'):
            sess._build_chase_op(
                {
                    'start_kind': 'heap',
                    'start_addr': 0x1000,
                    'owner_slot': 0x900,
                    'expected_owner': 0x1000,
                    'span': 128,
                    'max_hops': 1,
                    'double_read': False,
                    'steps': [{'next_off': 0xFFFFFFFF, 'span': 128, 'captures': [(0, 65)]}],
                },
                binary_mode=True,
            )

        with self.assertRaisesRegex(ValueError, 'walk_list_params_invalid'):
            sess._build_walk_list_op(
                {
                    'head_addr': 0x1000,
                    'owner_slot': 0x900,
                    'expected_owner': 0x1000,
                    'span': 64,
                    'next_off': 0,
                    'node_read_size': 64,
                    'node_span': 64,
                    'max_total_bytes': 262145,
                },
                binary_mode=False,
            )
        # Binary walk_list allows up to 2 MiB max_total_bytes
        _wf, wbody, _wj, _wb = sess._build_walk_list_op(
            {
                'head_addr': 0x1000,
                'owner_slot': 0x900,
                'expected_owner': 0x1000,
                'span': 64,
                'next_off': 0,
                'node_read_size': 64,
                'node_span': 64,
                'max_total_bytes': 1048576,
            },
            binary_mode=True,
        )
        self.assertGreater(len(wbody), 0)

        # Nested bundle rejected when packet active
        with self.assertRaisesRegex(ValueError, 'packet_already_active'):
            sess.bundle(4, 1000, [{'op': 'module', 'rva': 0, 'size': 4}])

        # Binding outside bundle rejected cleanly
        with self.assertRaisesRegex(ValueError, 'bundle_binding_outside_bundle'):
            sess.chase(
                start_kind='heap',
                start_addr={'ref_op': 0, 'ref_item': 0, 'byte_off': 0, 'add': 0},
                owner_slot=0x900,
                expected_owner=0x1000,
                span=64,
                max_hops=1,
                steps=[{'next_off': 0xFFFFFFFF, 'span': 64, 'captures': [(0, 8)]}],
            )

    def test_fast_discard_reasons_include_chase_and_bundle_overflow(self):
        from native.collector.packet_session import _FAST_DISCARD_REASONS

        for reason in (
            'chase_backlink_mismatch',
            'chase_index_out_of_bounds',
            'bundle_binding_overflow',
        ):
            self.assertIn(reason, _FAST_DISCARD_REASONS)

    def test_binary_mode_skips_text_formatting_and_preserves_validation(self):
        sess = object.__new__(BatchWatchSession)
        sess.packet_id = 5
        sess.pending_commands = 0
        sess.command_id = 5
        sess._packet_fast_mode = True
        sess._binary_active = True
        sess.game = {'pid': 1, 'creation': 2}
        sess._game_creation_str = '2'
        sess.build_id = 'b' * 64
        sess.connection_failed = False
        sess.module_greeting = {
            'binary_protocol': 1,
            'read_batch_protocol': 1,
            'read_batch_soft_protocol': 1,
            'read_single_protocol': 1,
            'max_read_size': 65536,
            'max_owner_span': 67108864,
            'max_batch_bytes': 262144,
        }
        sess._read_line = Mock(side_effect=AssertionError('must not format text read line'))
        sess._read_batch_token = Mock(side_effect=AssertionError('must not format text batch token'))
        sess._object_line = Mock(side_effect=AssertionError('must not format text object line'))

        common_id = {'pid': 1, 'creation_filetime': '2', 'build_id': 'b' * 64, 'packet_id': 5,
                     'pending': True, 'validated': False, 'mapping_validation': 'packet_rpm_anchors_fast_v1'}

        def fake_exchange(opcode, flags, body, kind, **_kw):
            if kind == 'native_pending_sample':
                return {**common_id, 'address': '0x1000', 'size': 4, 'owner_address': '0x900',
                        'expected_owner': '0x1000', 'double_read_equal': not bool(flags & 4),
                        'single_read': bool(flags & 4), 'torn_read_possible': bool(flags & 4),
                        'owner_anchor_checked': True, 'bytes': b'ABCD'}
            if kind == 'native_pending_batch_sample':
                cnt = struct.unpack_from('<H', body, 0)[0]
                return {**common_id, 'count': cnt, 'items_bytes': [b'ABCD'] * cnt,
                        'double_read_equal': True, 'owner_anchor_checked': True,
                        'object_lifetime': 'unproven', 'runtime_semantics': None, 'atomic_snapshot': False}
            if kind == 'native_pending_batch_soft_sample':
                cnt = struct.unpack_from('<H', body, 0)[0]
                return {**common_id, 'count': cnt, 'items': [(True, b'ABCD')] * cnt,
                        'double_read_equal': True, 'owner_anchor_checked': True,
                        'object_lifetime': 'unproven', 'runtime_semantics': None, 'atomic_snapshot': False}
            if kind == 'native_pending_object_snapshot':
                return {**common_id, 'object_address': '0x1000', 'vtable_rva': '0x10',
                        'vtable_checked_per_field': True, 'atomic_snapshot': False,
                        'owner_proven': False, 'runtime_semantics': None,
                        'fields': [{'offset': '0x0', 'size': 4, 'first_bytes': b'ABCD', 'stable': True, 'error': None}]}
            if kind == 'native_pending_object_batch':
                cnt = struct.unpack_from('<H', body, 0)[0]
                return {**common_id, 'soft': bool(flags & 2), 'count': cnt,
                        'vtable_checked_per_field': True, 'atomic_snapshot': False,
                        'owner_proven': False, 'runtime_semantics': None,
                        'items': [{'ok': True, 'error': None, 'object_address': hex(0x1000 + i * 64),
                                   'vtable_rva': '0x10',
                                   'fields': [{'offset': '0x0', 'size': 4, 'first_bytes': b'ABCD',
                                               'stable': True, 'error': None}]} for i in range(cnt)]}
            raise AssertionError(kind)

        sess._exchange_binary = fake_exchange
        self.assertEqual(sess.read(0x1000, 4, 0x900, 0x1000, 64), b'ABCD')
        self.assertEqual(sess.read_single(0x1000, 4, 0x900, 0x1000, 64, single_read=True), b'ABCD')
        # 64 large-address requests would exceed 3960 text chars but succeed in binary mode
        big_reqs = [(0x1000000000000000 + i * 64, 4, 0x2000000000000000, 0x1000000000000000, 0x10000) for i in range(64)]
        self.assertEqual(len(sess.read_batch(big_reqs)), 64)
        self.assertEqual(len(sess.read_batch_soft(big_reqs)), 64)
        self.assertEqual(sess.object_fields(0x1000, 0x10, ((0, 4),)), {(0, 4): b'ABCD'})
        obj_res = sess.object_batch([(0x1000 + i * 64, 0x10, ((0, 4),)) for i in range(2)], soft=True)
        self.assertEqual(len(obj_res), 2)
        with self.assertRaisesRegex(ValueError, 'watch_read_invalid'):
            sess.read(0x1000, 0, 0x900, 0x1000, 64)
        with self.assertRaisesRegex(ValueError, 'watch_object_invalid'):
            sess.object_fields(0, 0x10, ((0, 4),))

    def test_exec_read_batch_optional_uses_read_batch_soft_when_fast(self):
        k1 = (0x1000, 4, 0x900, 0x1000, 64)
        k2 = (0x1004, 4, 0x900, 0x1000, 64)
        k3 = (0x1008, 4, 0x900, 0x1000, 64)

        class _SoftSess:
            supports_read_batch = True
            supports_read_batch_soft = True
            _packet_fast_mode = True
            packet_id = 1
            connection_failed = False

            def __init__(self, fail_mode: str | None = None) -> None:
                self.fail_mode = fail_mode
                self.soft_calls: list[tuple] = []
                self.reads: list[tuple] = []

            def read_batch(self, _reqs):
                raise AssertionError('must prefer read_batch_soft')

            def read_batch_soft(self, reqs):
                self.soft_calls.append(tuple(reqs))
                if self.fail_mode == 'fatal_anchor':
                    self.packet_id = None
                    raise PacketAnchorChanged(1, 'owner_anchor_mismatch')
                if self.fail_mode == 'fatal_conn':
                    self.connection_failed = True
                    raise NativeReadError('collector_connection_failed')
                if self.fail_mode == 'soft_anchor':
                    raise PacketAnchorChanged(1, 'soft_retry')
                if self.fail_mode == 'soft_err':
                    raise NativeReadError('range_not_readable')
                return ((True, b'ABCD'), (False, 'owner_anchor_mismatch'), (True, b'EFGH'))

            def read(self, *req):
                self.reads.append(req)
                if req == k2:
                    raise NativeReadError('range_not_readable')
                return b'ABCD'

        ok_sess = _SoftSess()
        self.assertEqual(exec_read_batch_optional(ok_sess, [k1, k2, k3]), [b'ABCD', None, b'EFGH'])
        self.assertEqual(len(ok_sess.soft_calls), 1)
        self.assertEqual(ok_sess.reads, [])

        for mode in ('soft_anchor', 'soft_err'):
            fb_sess = _SoftSess(mode)
            self.assertEqual(exec_read_batch_optional(fb_sess, [k1, k2, k3]), [b'ABCD', None, b'ABCD'])
            self.assertEqual(fb_sess.reads, [k1, k2, k3])

        fatal_anchor = _SoftSess('fatal_anchor')
        with self.assertRaises(PacketAnchorChanged):
            exec_read_batch_optional(fatal_anchor, [k1, k2, k3])
        self.assertEqual(fatal_anchor.reads, [])

        fatal_conn = _SoftSess('fatal_conn')
        with self.assertRaises(NativeReadError):
            exec_read_batch_optional(fatal_conn, [k1, k2, k3])
        self.assertEqual(fatal_conn.reads, [])


if __name__ == '__main__':
    unittest.main()
