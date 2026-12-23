"""Tests for bounded read_batch / module_batch collector commands and fast pin stat gate."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import struct
import subprocess
import tempfile
import threading
import time
import unittest

from elite_access.menu_acquisition import CaptureControl
from elite_access.native_client import NativeReadError
from native.current_menu_probe import Limits
from native.module_watch import ModuleWatchReads, ModuleWatchSession
from native.registered_ui_acquisition import COLLECTOR_RELATIVE, ReadOnlyPins, RegisteredUiAcquisitionBackend


ROOT = Path(__file__).resolve().parents[1]
_STANDARD_COLLECTOR = ROOT / 'native' / 'build' / 'elite-native-collector.exe'
COLLECTOR = _STANDARD_COLLECTOR if _STANDARD_COLLECTOR.is_file() else (ROOT / COLLECTOR_RELATIVE)


@unittest.skipUnless(COLLECTOR.is_file(), 'collector binary not built')
class CollectorBatchProtocolTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.build_id = hashlib.sha256(COLLECTOR.read_bytes()).hexdigest()
        self.fixture = subprocess.Popen(
            [str(COLLECTOR), '--fixture'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8',
        )
        self.ready = json.loads(self.fixture.stdout.readline())['payload']
        self.game = {
            'pid': self.ready['pid'],
            'creation': int(self.ready['creation_filetime']),
            'path': str(COLLECTOR),
        }

    def tearDown(self):
        try:
            if self.fixture.poll() is None:
                self.fixture.stdin.write('exit\n')
                self.fixture.stdin.flush()
                self.fixture.wait(timeout=5)
        finally:
            self._tmp.cleanup()

    def test_read_batch_and_module_batch_validate_within_packet(self):
        addr = int(self.ready['address'], 0)
        owner_slot = int(self.ready['owner_address'], 0)
        vtable_rva = int(self.ready['vtable_rva'], 0)
        out = self.tmp / 'batch-ok.jsonl'
        with ModuleWatchSession(COLLECTOR, self.game, self.build_id, output=out) as sess:
            self.assertTrue(sess.supports_read_batch)
            sess.begin(20, 5000)
            io = ModuleWatchReads(sess, Limits(max_requests=20, max_seconds=5))
            io.phase = 'home_roster'
            keys = tuple((addr + i, 4, owner_slot, addr, 64) for i in range(0, 24, 4))
            vals = io.read_heap_values(keys, guard=lambda: None)
            self.assertEqual(b''.join(vals), b'EliteAccessOwnProcessFix')
            # All 6 heap reads executed in a single read_batch command.
            self.assertEqual(io.count, 1)

            mod_keys = ((0, 2), (vtable_rva, 16))
            mod_seen = []
            io.batch_module_recheck(mod_keys, lambda k: mod_seen.append(io.module_read(*k)),
                                    lambda: 10, lambda: None)
            self.assertEqual(mod_seen[0], b'MZ')
            self.assertEqual(struct.unpack('<2Q', mod_seen[1]), (0x1122334455667788, 0x8877665544332211))
            self.assertEqual(io.count, 2)

            end = sess.end()
            self.assertTrue(end['validated'])
            self.assertEqual(end['commands'], 2)

    def test_read_batch_rejects_invalidated_owner_anchor(self):
        addr = int(self.ready['address'], 0)
        owner_slot = int(self.ready['owner_address'], 0)
        out = self.tmp / 'batch-bad-owner.jsonl'
        self.fixture.stdin.write('invalidate\n')
        self.fixture.stdin.flush()
        self.fixture.stdout.readline()
        with ModuleWatchSession(COLLECTOR, self.game, self.build_id, output=out) as sess:
            sess.begin(10, 5000)
            with self.assertRaisesRegex(NativeReadError, 'owner_anchor_mismatch'):
                sess.read_batch(((addr, 4, owner_slot, addr, 64), (addr + 4, 4, owner_slot, addr, 64)))

    def test_read_batch_rejects_end_anchor_change(self):
        addr = int(self.ready['address'], 0)
        owner_slot = int(self.ready['owner_address'], 0)
        out = self.tmp / 'batch-end-anchor.jsonl'
        with ModuleWatchSession(COLLECTOR, self.game, self.build_id, output=out) as sess:
            sess.begin(10, 5000)
            vals = sess.read_batch(((addr, 4, owner_slot, addr, 64), (addr + 4, 4, owner_slot, addr, 64)))
            self.assertEqual(vals, (b'Elit', b'eAcc'))
            self.fixture.stdin.write('invalidate\n')
            self.fixture.stdin.flush()
            self.fixture.stdout.readline()
            with self.assertRaisesRegex(NativeReadError, 'packet_anchor_changed_at_end'):
                sess.end()


class FastPinStatGateTests(unittest.TestCase):
    def test_stat_fast_path_detects_modified_source_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            proj = Path(tmpdir)
            for rel in ('native/registered_ui_acquisition.py', 'native/registered_ui_probe.py',
                        'native/module_watch.py', 'src/elite_access/menu_acquisition.py'):
                target = proj / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('# stub\n', encoding='utf-8')
            col = proj / COLLECTOR_RELATIVE
            col.parent.mkdir(parents=True, exist_ok=True)
            col.write_bytes(b'MZfake-collector')
            sources = {
                rel: hashlib.sha256((proj / rel).read_bytes()).hexdigest()
                for rel in ('native/registered_ui_acquisition.py', 'native/registered_ui_probe.py',
                            'native/module_watch.py', 'src/elite_access/menu_acquisition.py')
            }
            pins = ReadOnlyPins('0' * 64, hashlib.sha256(col.read_bytes()).hexdigest(), sources)
            backend = RegisteredUiAcquisitionBackend(proj, pins)
            ev = threading.Event()
            ctrl = CaptureControl(ev, ev, time.monotonic() + 10)
            first = backend._verify_pins(ctrl)
            fast = backend._verify_pins(ctrl, allow_stat_fast=True)
            self.assertEqual(first, fast)
            # Mutating any pinned file immediately invalidates the stat snapshot and rejects.
            (proj / 'native/module_watch.py').write_text('# tampered!\n', encoding='utf-8')
            with self.assertRaises(Exception):
                backend._verify_pins(ctrl, allow_stat_fast=True)


class HomeFastEnabledBatchRegressionTests(unittest.TestCase):
    def test_namespace_header_does_not_desync_read_batch_queue(self):
        from types import SimpleNamespace
        from native.current_home_fast_enabled import BUILD_ID, HomeFastEnabled, _Layout

        small = ('components.itemRenderers::HomeButton', 0x40000)
        exemplar = (0x20000, 0x60000, small[1], 0x70000)
        peer = (0x21000, 0x60008, small[1], 0x71000)
        s, owner, traits, _display = peer
        traits_key = (s + 0x28, 8, owner, s, 0x90)
        lookup1 = (traits + 0x68, 8, s + 0x28, traits, 0xf0)
        lookup2 = (traits + 0x70, 8, s + 0x28, traits, 0xf0)
        ns_key = (0x15000, 16, 0x14008, 0x15000, 16)  # sorts BEFORE lookup1/lookup2!
        field_key = (s + 0xb9, 1, owner, s, 0xba)
        heap = {
            traits_key: struct.pack('<Q', traits),
            lookup1: b'\x23' * 8,
            lookup2: b'\x45' * 8,
            ns_key: struct.pack('<2Q', 604, 1023),
            field_key: b'\1',
        }
        image = {(0x800, 1): b'\x25'}

        class FakeBatchSession:
            packet_id = 12
            module_base = 0x10000
            module_size = 0x100000
            build_id = BUILD_ID
            connection_failed = False
            closed = False
            supports_read_batch = True
            max_read_batch_items = 64
            max_read_batch_bytes = 32768
            command_id = 12

            def read(self, *key):
                return heap[key]

            def read_batch(self, keys):
                return tuple(heap[k] for k in keys)

            def module_read(self, rva, size):
                return image[(rva, size)]

        session = FakeBatchSession()
        io = ModuleWatchReads(session, Limits(max_requests=50, max_seconds=5))
        io.phase = 'home_local_enabled'
        stored1 = (*lookup1[:2], exemplar[0] + 0x28, *lookup1[3:])
        stored2 = (*lookup2[:2], exemplar[0] + 0x28, *lookup2[3:])
        layout = _Layout(
            small, exemplar[0], 0xb9,
            ((ns_key, struct.pack('<2Q', 600, 1023)), (stored1, heap[lookup1]), (stored2, heap[lookup2])),
            tuple(image.items()),
            namespace_header=ns_key,
            namespace_min_used=3,
        )
        program = HomeFastEnabled(session, 10, session.module_base, ((exemplar, small), (peer, small)), (layout,))
        row = {
            'as3': peer[0], 'owner_slot': peer[1], 'traits': peer[2], 'display': peer[3],
            'class': {'qualified_name': small[0]},
        }
        self.assertEqual(program.read(io, row), (True, field_key))

    def test_late_text_recheck_consumes_read_batch_queue_via_packet_reads(self):
        from native.late_text_probe import _LateReads

        k1 = (0x20000, 8, 0x19000, 0x20000, 64)
        k2 = (0x20008, 8, 0x19000, 0x20000, 64)
        heap = {k1: b'\x11' * 8, k2: b'\x22' * 8}

        class FakeBatchSession:
            packet_id = 7
            module_base = 0x10000
            module_size = 0x100000
            connection_failed = False
            closed = False
            supports_read_batch = True
            max_read_batch_items = 64
            max_read_batch_bytes = 32768
            command_id = 7

            def read(self, *key):
                return heap[key]

            def read_batch(self, keys):
                return tuple(heap[k] for k in keys)

        session = FakeBatchSession()
        io = ModuleWatchReads(session, Limits(max_requests=50, max_seconds=5))
        io.phase = 'end_recheck'
        reader = _LateReads(io)
        self.assertEqual(reader.read(*k1), heap[k1])
        self.assertEqual(reader.read(*k2), heap[k2])
        before = io.count
        reader.recheck()
        # Both dependency reads were rechecked in a single read_batch command.
        self.assertEqual(io.count, before + 1)
        self.assertEqual(reader.dependencies[k1]['recheck_reads'], 1)
        self.assertEqual(reader.dependencies[k2]['recheck_reads'], 1)


if __name__ == '__main__':
    unittest.main()
