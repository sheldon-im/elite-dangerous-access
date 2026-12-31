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

from elite_access.native_client import NativeReadError
from native.hubs.scaleform.watch_reads import ModuleWatchReads
from native.collector.module_watch import ModuleWatchSession
from native.collector.packet_session import Limits, PacketAnchorChanged


ROOT = Path(__file__).resolve().parents[2]
COLLECTOR = ROOT / 'native' / 'build' / 'elite-native-collector.exe'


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
                if self.fixture.stdin and not self.fixture.stdin.closed:
                    self.fixture.stdin.write('exit\n')
                    self.fixture.stdin.flush()
                self.fixture.wait(timeout=5)
        finally:
            for stream in (self.fixture.stdin, self.fixture.stdout, self.fixture.stderr):
                if stream is not None and not stream.closed:
                    stream.close()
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

    def test_batch_item_byte_and_line_boundaries(self):
        wide_addr = int(self.ready['wide_address'], 0)
        wide_slot = wide_addr + 64
        out = self.tmp / 'batch-bounds.jsonl'
        with ModuleWatchSession(COLLECTOR, self.game, self.build_id, output=out) as sess:
            sess.begin(20, 10000, fast=True)
            # 64 items pass, 65 items rejected.
            items_64 = tuple((wide_addr + (i % 16) * 4, 4, wide_slot, wide_addr, 16384) for i in range(64))
            res_64 = sess.read_batch(items_64)
            self.assertEqual(len(res_64), 64)
            with self.assertRaises(ValueError):
                sess.read_batch(items_64 + ((wide_addr, 4, wide_slot, wide_addr, 16384),))

            # 256 KiB (16 * 16384 = 262144 bytes) passes, 262145 bytes rejected.
            items_256k = tuple((wide_addr, 16384, wide_slot, wide_addr, 16384) for _ in range(16))
            res_256k = sess.read_batch(items_256k)
            self.assertEqual(sum(len(x) for x in res_256k), 262144)
            with self.assertRaises(ValueError):
                sess.read_batch(items_256k + ((wide_addr, 1, wide_slot, wide_addr, 16384),))

            # module_batch: 64 items pass, 65 rejected; 256 KiB (4 * 65536) passes, 262145 rejected.
            mod_64 = tuple((0, 2) for _ in range(64))
            self.assertEqual(len(sess.module_batch(mod_64)), 64)
            with self.assertRaises(ValueError):
                sess.module_batch(mod_64 + ((0, 2),))
            mod_256k = tuple((0, 65536) for _ in range(4))
            self.assertEqual(sum(len(x) for x in sess.module_batch(mod_256k)), 262144)
            with self.assertRaises(ValueError):
                sess.module_batch(mod_256k + ((0, 1),))

        # Raw text-wire limits (4096-char line, 65 items, 262145 bytes).
        with ModuleWatchSession(COLLECTOR, self.game, self.build_id, output=self.tmp / 'batch-wire-line.jsonl', binary=False) as sess:
            sess.begin(10, 5000, fast=True)
            oversized = 'x' * 4097
            with self.assertRaisesRegex(NativeReadError, 'command_line_exceeds_4096'):
                sess._exchange(oversized, 'native_error')

        # Also verify raw collector rejects 65 items and 262145 bytes on wire.
        raw_out = self.tmp / 'batch-wire-bounds.jsonl'
        with ModuleWatchSession(COLLECTOR, self.game, self.build_id, output=raw_out, binary=False) as sess:
            sess.begin(10, 5000, fast=True)
            tok = f'{wide_addr:#x}:4:{wide_slot:#x}:{wide_addr:#x}:0x4000'
            with self.assertRaisesRegex(NativeReadError, 'batch_count_exceeds_64'):
                sess._exchange('read_batch ' + ' '.join([tok] * 65), 'native_pending_batch_sample')
        with ModuleWatchSession(COLLECTOR, self.game, self.build_id, output=self.tmp / 'batch-wire-bytes.jsonl', binary=False) as sess:
            sess.begin(10, 5000, fast=True)
            big_tok = f'{wide_addr:#x}:16384:{wide_slot:#x}:{wide_addr:#x}:0x4000'
            one_tok = f'{wide_addr:#x}:1:{wide_slot:#x}:{wide_addr:#x}:0x4000'
            with self.assertRaisesRegex(NativeReadError, 'batch_bytes_exceeds_262144'):
                sess._exchange('read_batch ' + ' '.join([big_tok] * 16 + [one_tok]), 'native_pending_batch_sample')

    def test_object_fields_compact_hex_in_packet_mode(self):
        addr = int(self.ready['address'], 0)
        vtable_rva = int(self.ready['vtable_rva'], 0)
        out = self.tmp / 'object-compact.jsonl'
        with ModuleWatchSession(COLLECTOR, self.game, self.build_id, output=out) as sess:
            self.assertTrue(sess._greeting().get('object_compact_hex'))
            for fast in (False, True):
                with self.subTest(fast=fast):
                    sess.begin(5, 5000, fast=fast)
                    fields = sess.object_fields(addr + 256, vtable_rva, ((0, 8), (8, 16)))
                    self.assertEqual(len(fields[(0, 8)]), 8)
                    self.assertEqual(len(fields[(8, 16)]), 16)
                    end = sess.end_retry()
                    self.assertTrue(end['validated'])

    def test_object_batch_soft_isolates_vtable_mismatch_and_chunks(self):
        addr = int(self.ready['address'], 0)
        vtable_rva = int(self.ready['vtable_rva'], 0)
        guard_addr = int(self.ready['guard_address'], 0)
        out = self.tmp / 'object-batch-soft.jsonl'
        with ModuleWatchSession(COLLECTOR, self.game, self.build_id, output=out) as sess:
            self.assertTrue(sess.supports_object_batch_soft)
            sess.begin(10, 5000, fast=True)
            reqs = [
                (addr + 256, vtable_rva, ((0, 8), (8, 16))),
                (addr + 256, 0x0, ((0, 8),)),
                (guard_addr, vtable_rva, ((0, 8),)),
                (addr + 512, vtable_rva, ((0, 8),)),
            ]
            res = sess.object_batch(reqs, soft=True)
            self.assertEqual(len(res), 4)
            self.assertTrue(res[0][0])
            self.assertEqual(len(res[0][1][(0, 8)]), 8)
            self.assertEqual(len(res[0][1][(8, 16)]), 16)
            self.assertEqual(res[1], (False, 'object_vtable_mismatch'))
            self.assertEqual(res[2], (False, 'read_failed_or_partial'))
            self.assertTrue(res[3][0])
            end = sess.end_retry()
            self.assertTrue(end['validated'])
            self.assertEqual(end['anchors'], 2)

            # 17 objects x 4 fields = 68 total fields (>64 per-command cap) chunks into 2 commands.
            sess.begin(10, 5000, fast=True)
            many = [(addr + 256, vtable_rva, ((0, 8), (8, 8), (16, 8), (24, 8))) for _ in range(17)]
            many_res = sess.object_batch(many, soft=True)
            self.assertEqual(len(many_res), 17)
            self.assertTrue(all(ok for ok, _ in many_res))
            end2 = sess.end_retry()
            self.assertTrue(end2['validated'])
            self.assertEqual(end2['commands'], 2)

    def test_read_batch_soft_and_opt_in_single_read(self):
        addr = int(self.ready['address'], 0)
        slot = int(self.ready['heap_owner_address'], 0)
        guard_addr = int(self.ready['guard_address'], 0)
        out = self.tmp / 'soft-and-single.jsonl'
        with ModuleWatchSession(COLLECTOR, self.game, self.build_id, output=out) as sess:
            self.assertTrue(sess.supports_read_batch_soft)
            self.assertTrue(sess.supports_read_single)
            sess.begin(10, 5000, fast=True)
            soft_res = sess.read_batch_soft((
                (addr, 4, slot, addr, 4096),
                (addr, 4, slot, addr - 8, 4096),
                (guard_addr, 4, slot, addr, 8192),
            ))
            self.assertEqual(soft_res[0], (True, b'Elit'))
            self.assertEqual(soft_res[1], (False, 'owner_anchor_mismatch'))
            self.assertEqual(soft_res[2], (False, 'read_failed_or_partial'))

            with self.assertRaisesRegex(ValueError, 'single_read_opt_in_required'):
                sess.read_single(addr, 8, slot, addr, 4096)
            with self.assertRaisesRegex(ValueError, 'single_read_size_exceeds_64'):
                sess.read_single(addr, 65, slot, addr, 4096, single_read=True)
            with self.assertRaisesRegex(ValueError, 'single_read_size_exceeds_64'):
                sess.read_batch(((addr, 65, slot, addr, 4096),), single_read=True)

            s_raw = sess.read_single(addr, 28, slot, addr, 4096, single_read=True)
            self.assertEqual(s_raw, b'EliteAccessOwnProcessFixture')
            b_raw = sess.read_batch(((addr, 4, slot, addr, 4096), (addr + 4, 6, slot, addr, 4096)), single_read=True)
            self.assertEqual(b_raw, (b'Elit', b'eAcces'))
            end = sess.end_retry()
            self.assertTrue(end['validated'])

            # Normal mode (fast=False) forbids opt-in single_read and soft modes.
            sess.begin(5, 5000, fast=False)
            with self.assertRaisesRegex(ValueError, 'single_read_unavailable'):
                sess.read_single(addr, 8, slot, addr, 4096, single_read=True)
            with self.assertRaisesRegex(ValueError, 'object_batch_soft_requires_fast_mode'):
                sess.object_batch(((addr + 256, int(self.ready['vtable_rva'], 0), ((0, 8),)),), soft=True)
            with self.assertRaisesRegex(ValueError, 'read_batch_soft_requires_fast_mode'):
                sess.read_batch_soft(((addr, 4, slot, addr, 4096),))
            sess.end_retry()

    def _setup_graph(self):
        self.fixture.stdin.write('setup-graph\n')
        self.fixture.stdin.flush()
        row = json.loads(self.fixture.stdout.readline())
        self.assertEqual(row['kind'], 'fixture_graph_ready')
        return {k: int(v, 0) for k, v in row['payload'].items()}

    def test_chase_walk_list_and_bundle_binary_vs_text_parity(self):
        graph = self._setup_graph()
        vtable_rva = int(self.ready['vtable_rva'], 0)
        results_by_mode = {}
        for mode in ('binary', 'text'):
            out = self.tmp / f'phase2-{mode}.jsonl'
            with ModuleWatchSession(
                COLLECTOR,
                self.game,
                self.build_id,
                output=out,
                binary=(mode == 'binary'),
            ) as sess:
                self.assertEqual(sess.binary_active, mode == 'binary')
                self.assertTrue(sess.supports_binary)
                self.assertTrue(sess.supports_chase)
                self.assertTrue(sess.supports_walk_list)
                self.assertTrue(sess.supports_bundle)

                sess.begin(20, 10000, fast=True)
                # 1. Repeat 12-hop chase with vtable check, backlink prev_node, captures
                ch = sess.chase(
                    start_kind='heap',
                    start_addr=graph['chase_head'],
                    owner_slot=graph['chase_slot'],
                    expected_owner=graph['chase_head'],
                    span=64,
                    max_hops=16,
                    stop_addr=0,
                    repeat=True,
                    soft=False,
                    double_read=True,
                    steps=[{
                        'next_off': 0x10,
                        'span': 64,
                        'expected_vtable_rva': vtable_rva,
                        'backlink_off': 0x18,
                        'backlink_mode': 'prev_node',
                        'captures': [(0x20, 8)],
                    }],
                )
                self.assertEqual(ch['stop_reason'], 'null_ptr')
                self.assertEqual(len(ch['hops']), 12)
                self.assertTrue(ch['double_read_equal'])
                self.assertEqual(
                    [int.from_bytes(h['captures'][0], 'little') for h in ch['hops']],
                    list(range(12)),
                )

                # 2. Module RVA start -> chase_head -> indexed_table[2*8] -> hop1
                ch_idx = sess.chase(
                    start_kind='module_rva',
                    rva=graph['chase_mod_rva'],
                    max_hops=4,
                    steps=[
                        {'next_off': 0x0, 'span': 8, 'captures': []},
                        {'next_off': 0x30, 'span': 64, 'captures': [(0x28, 8)]},
                        {'next_off': 0x0, 'span': 64, 'index_scale': 8, 'captures': []},
                        {'next_off': 0xFFFFFFFF, 'span': 64, 'expected_vtable_rva': vtable_rva, 'captures': [(0x20, 8)]},
                    ],
                )
                self.assertEqual(ch_idx['stop_reason'], 'completed')
                self.assertEqual(len(ch_idx['hops']), 4)
                self.assertEqual(int.from_bytes(ch_idx['hops'][-1]['captures'][0], 'little'), 1)

                # 3. Walk 200-node list + head_only + extract_ranges + filter
                wl = sess.walk_list(
                    head_addr=graph['list_head'],
                    owner_slot=graph['list_head_slot'],
                    expected_owner=graph['list_head'],
                    span=64,
                    sentinel=0,
                    next_off=0x00,
                    prev_off=0x08,
                    node_read_size=64,
                    node_span=64,
                    max_nodes=512,
                    max_total_bytes=65536,
                    anchor_mode='head_only',
                    filter={'offset': 0x10, 'mask': 0xFF, 'eq': 1, 'mode': 'skip'},
                    extract_ranges=[(0x18, 8)],
                )
                self.assertEqual(wl['visited_count'], 200)
                self.assertEqual(wl['emitted_count'], 100)
                self.assertEqual(wl['stop_reason'], 'sentinel')
                self.assertEqual(wl['anchor_mode'], 'head_only')
                self.assertEqual(
                    [int.from_bytes(n['bytes'], 'little') for n in wl['nodes'][:3]],
                    [0xA000, 0xA002, 0xA004],
                )

                # 4. Cycle guard in walk_list
                wl_cyc = sess.walk_list(
                    head_addr=graph['cycle_head'],
                    owner_slot=graph['cycle_head_slot'],
                    expected_owner=graph['cycle_head'],
                    span=64,
                    sentinel=0,
                    next_off=0x00,
                    node_read_size=16,
                    node_span=64,
                    max_nodes=32,
                    max_total_bytes=4096,
                    anchor_mode='all',
                )
                self.assertEqual(wl_cyc['stop_reason'], 'cycle')
                self.assertEqual(wl_cyc['visited_count'], 3)

                # Nested bundle rejected when packet active
                with self.assertRaisesRegex(ValueError, 'packet_already_active'):
                    sess.bundle(4, 1000, [{'op': 'module', 'rva': 0, 'size': 4}])

                end = sess.end_retry()
                self.assertTrue(end['validated'])

                # 5. Bundles covering all sub-op types (read, read_single, read_batch, read_batch_soft,
                #    module, module_batch, object, object_batch, chase, walk_list) across binary & text
                addr_fix = int(self.ready['address'], 0)
                slot_fix = int(self.ready['heap_owner_address'], 0)
                guard_fix = int(self.ready['guard_address'], 0)
                bnd_a = sess.bundle(
                    16,
                    5000,
                    [
                        {'op': 'read', 'address': graph['chase_head'] + 0x10, 'size': 8,
                         'owner_slot': graph['chase_slot'], 'expected_owner': graph['chase_head'], 'span': 64},
                        {'op': 'read_single', 'address': {'ref_op': 0, 'ref_item': 0, 'byte_off': 0, 'add': 0x20}, 'size': 8,
                         'owner_slot': graph['chase_slot'], 'expected_owner': graph['chase_head'], 'span': 128},
                        {'op': 'read_batch', 'requests': [(addr_fix, 4, slot_fix, addr_fix, 4096)]},
                        {'op': 'read_batch_soft', 'requests': [
                            (addr_fix, 4, slot_fix, addr_fix, 4096),
                            (guard_fix, 4, slot_fix, addr_fix, 8192),
                        ]},
                        {'op': 'module', 'rva': 0, 'size': 4},
                        {'op': 'module_batch', 'requests': [(0, 4), (4, 4)]},
                        {'op': 'object', 'address': addr_fix + 256, 'vtable_rva': vtable_rva, 'fields': [(0, 8), (8, 8)]},
                    ],
                    fast=True,
                )
                self.assertTrue(bnd_a['validated'])
                self.assertEqual([r['op'] for r in bnd_a['results']], [
                    'read', 'read_single', 'read_batch', 'read_batch_soft', 'module', 'module_batch', 'object',
                ])
                self.assertEqual(int.from_bytes(bnd_a['results'][1]['bytes'], 'little'), 1)
                self.assertEqual(bnd_a['results'][2]['items'], (b'Elit',))
                self.assertEqual(bnd_a['results'][3]['items'][0], (True, b'Elit'))
                self.assertFalse(bnd_a['results'][3]['items'][1][0])
                self.assertEqual(bnd_a['results'][4]['bytes'][:2], b'MZ')
                self.assertEqual(len(bnd_a['results'][5]['items']), 2)
                self.assertEqual(len(bnd_a['results'][6]['fields'][(0, 8)]), 8)

                bnd_b = sess.bundle(
                    16,
                    5000,
                    [
                        {'op': 'object_batch', 'soft': True, 'requests': [
                            (addr_fix + 256, vtable_rva, ((0, 8),)),
                            (addr_fix + 256, 0, ((0, 8),)),
                        ]},
                        {'op': 'chase', 'start_kind': 'heap', 'start_addr': graph['chase_head'] + 64,
                         'owner_slot': graph['chase_slot'], 'expected_owner': graph['chase_head'], 'span': 128,
                         'max_hops': 1, 'double_read': False,
                         'steps': [{'next_off': 0xFFFFFFFF, 'span': 64, 'captures': [(0x20, 8)]}]},
                        {'op': 'walk_list', 'head_addr': graph['list_head'], 'owner_slot': graph['list_head_slot'],
                         'expected_owner': graph['list_head'], 'span': 64, 'sentinel': 0,
                         'next_off': 0, 'node_read_size': 64, 'node_span': 64,
                         'max_nodes': 4, 'max_total_bytes': 4096, 'anchor_mode': 'head_only',
                         'extract_ranges': [(0x18, 8)]},
                    ],
                    fast=True,
                )
                self.assertTrue(bnd_b['validated'])
                self.assertEqual([r['op'] for r in bnd_b['results']], ['object_batch', 'chase', 'walk_list'])
                self.assertTrue(bnd_b['results'][0]['items'][0][0])
                self.assertFalse(bnd_b['results'][0]['items'][1][0])
                hop0_cap = int.from_bytes(bnd_b['results'][1]['hops'][0]['captures'][0], 'little')
                self.assertEqual(hop0_cap, int.from_bytes(bnd_a['results'][1]['bytes'], 'little'))
                self.assertEqual(len(bnd_b['results'][2]['nodes']), 4)

                results_by_mode[mode] = (
                    [n['bytes'] for n in wl['nodes']],
                    [h['captures'][0] for h in ch['hops']],
                    bnd_a['results'][4]['bytes'],
                    bnd_a['results'][5]['items'],
                    bnd_a['results'][6]['fields'],
                    bnd_b['results'][0]['items'],
                    bnd_b['results'][2]['nodes'],
                    hop0_cap,
                )

            # Verify audit JSONL log schema integrity (ELITE_ACCESS_RAW_COLLECTOR_LOG=1 contract)
            rows = [json.loads(line) for line in out.read_text(encoding='utf-8').splitlines()]
            kinds = [r['kind'] for r in rows]
            self.assertEqual(kinds[0], 'native_identity')
            self.assertEqual(kinds[1], 'native_server_ready')
            self.assertIn('native_pending_walk_list', kinds)
            self.assertIn('native_bundle_finished', kinds)
            self.assertEqual(kinds[-2], 'native_server_stopped')
            self.assertEqual(kinds[-1], 'native_metrics')
            for r in rows:
                self.assertEqual(r['schema'], 1)
                self.assertEqual(r['source'], 'native')
                self.assertIsInstance(r['observed_at'], str)
                self.assertIsInstance(r['qpc_ns'], int)

        self.assertEqual(results_by_mode['binary'], results_by_mode['text'])

    def test_chase_index_scale_soft_and_bundle_end_anchor_discard(self):
        graph = self._setup_graph()
        vtable_rva = int(self.ready['vtable_rva'], 0)
        out = self.tmp / 'phase2-edge.jsonl'
        with ModuleWatchSession(COLLECTOR, self.game, self.build_id, output=out) as sess:
            # index_scale chain: read base idx=2 (in indexed_table via indirect capture)
            sess.begin(10, 5000, fast=True)
            # Capture scaleIdx=2 at +0x28 from chase_head, then index indexed_table[2*8] -> hop1, capture hop1+0x20 == 1
            ch = sess.chase(
                start_kind='heap',
                start_addr=graph['chase_head'],
                owner_slot=graph['chase_slot'],
                expected_owner=graph['chase_head'],
                span=64,
                max_hops=2,
                steps=[
                    {
                        'next_off': 0x10,
                        'span': 64,
                        'captures': [(0x28, 8)],
                    },
                    {
                        'next_off': 0xFFFFFFFF,
                        'span': 64,
                        'expected_vtable_rva': vtable_rva,
                        'captures': [(0x20, 8)],
                    },
                ],
            )
            self.assertEqual(len(ch['hops']), 2)
            # Also test chase soft=True on bad vtable at hop 0 -> returns stop_reason='object_vtable_mismatch' without discarding packet
            ch_soft = sess.chase(
                start_kind='heap',
                start_addr=graph['chase_head'],
                owner_slot=graph['chase_slot'],
                expected_owner=graph['chase_head'],
                span=64,
                max_hops=2,
                soft=True,
                steps=[{
                    'next_off': 0x10,
                    'span': 64,
                    'expected_vtable_rva': 0x1000,
                    'captures': [(0x20, 8)],
                }],
            )
            self.assertEqual(ch_soft['stop_reason'], 'vtable_mismatch')
            self.assertEqual(len(ch_soft['hops']), 0)
            # Reject >64B capture when double_read=False
            with self.assertRaisesRegex(ValueError, 'chase_capture_invalid'):
                sess.chase(
                    start_kind='heap',
                    start_addr=graph['chase_head'],
                    owner_slot=graph['chase_slot'],
                    expected_owner=graph['chase_head'],
                    span=128,
                    max_hops=1,
                    double_read=False,
                    steps=[{'next_off': 0xFFFFFFFF, 'span': 128, 'captures': [(0, 65)]}],
                )
            self.assertTrue(sess.end_retry()['validated'])

            # Test index_scale step reading indexed_table[captured_u64 * 8] via bundle $var binding into chase
            bnd = sess.bundle(
                6,
                5000,
                [
                    {
                        'op': 'read',
                        'address': graph['chase_head'] + 0x28,
                        'size': 8,
                        'owner_slot': graph['chase_slot'],
                        'expected_owner': graph['chase_head'],
                        'span': 64,
                    },
                    {
                        'op': 'chase',
                        'start_kind': 'heap',
                        'start_addr': graph['chase_head'],
                        'owner_slot': graph['chase_slot'],
                        'expected_owner': graph['chase_head'],
                        'span': 64,
                        'max_hops': 2,
                        'steps': [
                            {'next_off': 0x10, 'span': 64, 'captures': [(0x28, 8)]},
                            {'next_off': 0xFFFFFFFF, 'span': 64, 'captures': [(0x20, 8)]},
                        ],
                    },
                ],
                fast=True,
            )
            self.assertTrue(bnd['validated'])

            # Invalidate owner anchor and verify bundle reports PacketAnchorChanged and recovers cleanly
            addr = int(self.ready['address'], 0)
            slot = int(self.ready['owner_address'], 0)
            self.fixture.stdin.write('invalidate\n')
            self.fixture.stdin.flush()
            self.fixture.stdout.readline()
            with self.assertRaises(PacketAnchorChanged) as ctx:
                sess.bundle(
                    4,
                    5000,
                    [{
                        'op': 'read',
                        'address': addr,
                        'size': 8,
                        'owner_slot': slot,
                        'expected_owner': addr,
                        'span': 4096,
                    }],
                    fast=True,
                )
            self.assertEqual(ctx.exception.failed_op_index, 0)
            # Session remains healthy for another bundle on graph!
            bnd2 = sess.bundle(
                4,
                5000,
                [{
                    'op': 'read',
                    'address': graph['chase_head'],
                    'size': 8,
                    'owner_slot': graph['chase_slot'],
                    'expected_owner': graph['chase_head'],
                    'span': 64,
                }],
                fast=True,
            )
            self.assertTrue(bnd2['validated'])

            # Recoverable fast-mode discards: null $var binding & chase_invalid_pointer keep connection_failed=False
            wide_addr = int(self.ready['wide_address'], 0)
            wide_slot = wide_addr + 64
            with self.assertRaises(PacketAnchorChanged) as ctx_bind:
                sess.bundle(
                    4,
                    5000,
                    [
                        {'op': 'read', 'address': wide_addr, 'size': 8,
                         'owner_slot': wide_slot, 'expected_owner': wide_addr, 'span': 128},
                        {'op': 'read', 'address': {'ref_op': 0, 'ref_item': 0, 'byte_off': 0, 'add': 0x10}, 'size': 4,
                         'owner_slot': wide_slot, 'expected_owner': wide_addr, 'span': 128},
                    ],
                    fast=True,
                )
            self.assertEqual(ctx_bind.exception.reason, 'bundle_binding_invalid_pointer')
            self.assertFalse(sess.connection_failed)

            sess.begin(4, 5000, fast=True)
            with self.assertRaises(PacketAnchorChanged) as ctx_chase:
                sess.chase(
                    start_kind='heap',
                    start_addr=graph['chase_head'] + 64,
                    owner_slot=graph['chase_slot'],
                    expected_owner=graph['chase_head'],
                    span=128,
                    max_hops=2,
                    soft=False,
                    steps=[
                        {'next_off': 0x20, 'span': 64, 'captures': []},
                        {'next_off': 0xFFFFFFFF, 'span': 64, 'captures': [(0, 8)]},
                    ],
                )
            self.assertEqual(ctx_chase.exception.reason, 'chase_invalid_pointer')
            self.assertFalse(sess.connection_failed)
            self.assertIsNone(sess.packet_id)

            # Fast-mode recovery for chase_backlink_mismatch, chase_index_out_of_bounds, bundle_binding_overflow
            sess.begin(4, 5000, fast=True)
            with self.assertRaises(PacketAnchorChanged) as ctx_bl:
                sess.chase(
                    start_kind='heap',
                    start_addr=graph['chase_head'],
                    owner_slot=graph['chase_slot'],
                    expected_owner=graph['chase_head'],
                    span=64,
                    max_hops=1,
                    soft=False,
                    steps=[{
                        'next_off': 0xFFFFFFFF,
                        'span': 64,
                        'backlink_off': 0x18,
                        'backlink_mode': 'explicit_addr',
                        'backlink_addr': 0x1234,
                        'captures': [],
                    }],
                )
            self.assertEqual(ctx_bl.exception.reason, 'chase_backlink_mismatch')
            self.assertFalse(sess.connection_failed)
            self.assertIsNone(sess.packet_id)

            sess.begin(4, 5000, fast=True)
            with self.assertRaises(PacketAnchorChanged) as ctx_idx:
                sess.chase(
                    start_kind='heap',
                    start_addr=graph['chase_head'],
                    owner_slot=graph['chase_slot'],
                    expected_owner=graph['chase_head'],
                    span=64,
                    max_hops=2,
                    soft=False,
                    steps=[
                        {'next_off': 0x10, 'span': 64, 'captures': [(0x28, 8)]},
                        {'next_off': 0x0, 'span': 16, 'index_scale': 8, 'captures': []},
                    ],
                )
            self.assertEqual(ctx_idx.exception.reason, 'chase_index_out_of_bounds')
            self.assertFalse(sess.connection_failed)
            self.assertIsNone(sess.packet_id)

            with self.assertRaises(PacketAnchorChanged) as ctx_ovf:
                sess.bundle(
                    4,
                    5000,
                    [
                        {'op': 'read', 'address': graph['chase_head'] + 0x20, 'size': 8,
                         'owner_slot': graph['chase_slot'], 'expected_owner': graph['chase_head'], 'span': 64},
                        {'op': 'read',
                         'address': {'ref_op': 0, 'ref_item': 0, 'byte_off': 0, 'add': -1},
                         'size': 4,
                         'owner_slot': graph['chase_slot'], 'expected_owner': graph['chase_head'], 'span': 64},
                    ],
                    fast=True,
                )
            self.assertEqual(ctx_ovf.exception.reason, 'bundle_binding_overflow')
            self.assertFalse(sess.connection_failed)
            self.assertIsNone(sess.packet_id)

            # Soft chase ending on null_ptr / stop_addr / unvalidated pointer must NOT anchor the terminal next slot
            sess.begin(4, 5000, fast=True)
            ch_null = sess.chase(
                start_kind='heap',
                start_addr=graph['chase_head'] + 11 * 64,
                owner_slot=graph['chase_slot'],
                expected_owner=graph['chase_head'],
                span=12 * 64,
                max_hops=2,
                soft=True,
                steps=[{'next_off': 0x10, 'span': 64, 'captures': []}],
            )
            self.assertEqual(ch_null['stop_reason'], 'null_ptr')
            end_null = sess.end_retry()
            self.assertTrue(end_null['validated'])
            self.assertEqual(end_null['anchors'], 1)

            sess.begin(4, 5000, fast=True)
            ch_stop = sess.chase(
                start_kind='heap',
                start_addr=graph['chase_head'],
                owner_slot=graph['chase_slot'],
                expected_owner=graph['chase_head'],
                span=64,
                max_hops=2,
                stop_addr=graph['chase_head'] + 64,
                soft=True,
                steps=[{'next_off': 0x10, 'span': 64, 'captures': []}],
            )
            self.assertEqual(ch_stop['stop_reason'], 'stop_addr')
            end_stop = sess.end_retry()
            self.assertTrue(end_stop['validated'])
            self.assertEqual(end_stop['anchors'], 1)

            sess.begin(4, 5000, fast=True)
            ch_bad = sess.chase(
                start_kind='heap',
                start_addr=graph['chase_head'] + 64,
                owner_slot=graph['chase_slot'],
                expected_owner=graph['chase_head'],
                span=128,
                max_hops=2,
                soft=True,
                steps=[{'next_off': 0x20, 'span': 64, 'captures': []}],
            )
            self.assertEqual(ch_bad['stop_reason'], 'read_error')
            end_bad = sess.end_retry()
            self.assertTrue(end_bad['validated'])
            self.assertEqual(end_bad['anchors'], 1)


class ModuleWatchReadsBatchRegressionTests(unittest.TestCase):
    def test_read_heap_values_and_recheck_preserve_batch_order(self):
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
        io = ModuleWatchReads(session, Limits(max_requests=64, max_seconds=5))
        io.phase = 'home_roster'
        self.assertEqual(io.read_heap_values((k1, k2), guard=lambda: None), (heap[k1], heap[k2]))
        self.assertEqual(io.count, 1)
        io.recheck()
        self.assertEqual(io.count, 2)


if __name__ == '__main__':
    unittest.main()
