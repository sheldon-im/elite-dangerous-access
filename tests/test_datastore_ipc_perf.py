"""Regression & performance tests for PR 2: DataStore lazy/batched/incremental reads and IPC pipe buffering."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from elite_access import native_client
from elite_access.native_client import NativeReadError, NativeReadSession
from native.core.datastore import DataStoreBridge, KNOWN_DATASTORE_PROFILES_BY_BUILD

BUILD_ID = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
MODULE_BASE = 0x7FF600000000


class _InstrumentedMemorySession:
    """Fake memory session enforcing read_batch wire/byte/item limits and counting IPC calls."""

    effective_max_read_size = 65536
    effective_max_owner_span = 67108864
    effective_max_batch_bytes = 262144
    max_read_batch_items = 64
    max_read_batch_line_chars = 3960

    def __init__(self, *, supports_read_batch: bool = True) -> None:
        self.build_id = BUILD_ID
        self.module_base = MODULE_BASE
        self.supports_read_batch = supports_read_batch
        self.packet_id: int | None = 1
        self._mem: dict[int, bytearray] = {}
        self._next_alloc = 0x26A00000000
        self.read_calls: list[tuple[int, int]] = []
        self.batch_calls: list[list[tuple[int, int, int, int, int]]] = []
        self.fail_next_batch = False

    def reset_counts(self) -> None:
        self.read_calls.clear()
        self.batch_calls.clear()

    def alloc(self, size: int, *, align: int = 0x1000) -> int:
        addr = (self._next_alloc + align - 1) & ~(align - 1)
        self._next_alloc = addr + max(size, align)
        self._mem[addr] = bytearray(size)
        return addr

    def write(self, addr: int, data: bytes) -> None:
        for base, buf in self._mem.items():
            if base <= addr and addr + len(data) <= base + len(buf):
                off = addr - base
                buf[off:off + len(data)] = data
                return
        if self.module_base <= addr < self.module_base + 0x8000000:
            self._mem[addr] = bytearray(data)
            return
        raise AssertionError(f'Unallocated fake address {hex(addr)} size={len(data)}')

    def _raw_read(self, addr: int, size: int) -> bytes:
        for base, buf in self._mem.items():
            if base <= addr and addr + size <= base + len(buf):
                off = addr - base
                return bytes(buf[off:off + size])
        raise ValueError(f'Unmapped fake read {hex(addr)}+{size}')

    def module_batch(self, requests):
        return tuple(self._raw_read(self.module_base + rva, sz) for rva, sz in requests)

    def _checked_read(self, address: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
        assert 1 <= size <= self.effective_max_read_size
        assert 1 <= span <= self.effective_max_owner_span
        assert expected_owner <= address and address + size <= expected_owner + span
        stored = struct.unpack('<Q', self._raw_read(owner_slot, 8))[0]
        assert stored == expected_owner
        return self._raw_read(address, size)

    def read(self, address: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
        self.read_calls.append((address, size))
        return self._checked_read(address, size, owner_slot, expected_owner, span)

    def read_batch(self, requests):
        if self.fail_next_batch:
            self.fail_next_batch = False
            raise NativeReadError('synthetic_batch_error')
        assert self.supports_read_batch
        assert 1 <= len(requests) <= min(self.max_read_batch_items, 64)
        total_bytes = sum(r[1] for r in requests)
        assert total_bytes <= self.effective_max_batch_bytes
        line = 'read_batch ' + ' '.join(
            f'{a:#x}:{sz}:{oslot:#x}:{eown:#x}:{sp:#x}' for a, sz, oslot, eown, sp in requests
        )
        assert len(line) <= self.max_read_batch_line_chars, f'line too long: {len(line)}'
        self.batch_calls.append(list(requests))
        return tuple(self._checked_read(*req) for req in requests)


def _build_datastore_fixture(
    tree: dict,
    *,
    nodes_cap: int = 16384,
    sparse_stride: int = 1,
    supports_read_batch: bool = True,
):
    s = _InstrumentedMemorySession(supports_read_batch=supports_read_batch)
    prof = KNOWN_DATASTORE_PROFILES_BY_BUILD[BUILD_ID]

    slab = s.alloc(0x1000)
    real_ds = slab + prof.slab_instance_offset
    s.write(MODULE_BASE + prof.pool_slab_rva, struct.pack('<Q', slab))

    nodes_ptr = s.alloc(nodes_cap * 48)
    st_cap = 0x4000
    st_start = s.alloc(st_cap)
    st_base = st_start + st_cap - 16
    sym_to_id: dict[str, int] = {'': 0}

    def intern_sym(name: str) -> int:
        if name in sym_to_id:
            return sym_to_id[name]
        sid = len(sym_to_id)
        sym_to_id[name] = sid
        sbuf = s.alloc(0x80, align=16)
        s.write(sbuf + 6, name.encode('utf-8') + b'\x00')
        s.write(st_base - sid * 16, struct.pack('<Q', sbuf))
        return sid

    def alloc_val(val) -> int:
        if isinstance(val, list):
            vobj = s.alloc(0x100, align=16)
            s.write(vobj + 0x00, struct.pack('<QQ', MODULE_BASE + prof.vt_list, 1))
            elem_ptrs = [alloc_val(x) for x in val]
            arr_ptr = s.alloc(max(0x40, len(elem_ptrs) * 8 + 0x20), align=16)
            for ei, ep in enumerate(elem_ptrs):
                s.write(arr_ptr + ei * 8, struct.pack('<Q', ep))
            s.write(vobj + 0x80, struct.pack('<QQ', len(elem_ptrs), arr_ptr))
            return vobj
        if isinstance(val, tuple) and len(val) == 2 and val[0] == '__reactive__':
            mapping = val[1]
            vobj = s.alloc(0x80, align=16)
            nbkts = 7
            bkt_arr = s.alloc(nbkts * 8 + 0x20, align=16)
            for bi in range(nbkts):
                s.write(bkt_arr + bi * 8, struct.pack('<Q', bkt_arr + bi * 8))
            for idx_k, (rk, rv) in enumerate(mapping.items()):
                bi = idx_k % nbkts
                head = bkt_arr + bi * 8
                old_first = struct.unpack('<Q', s._raw_read(head, 8))[0]
                node = s.alloc(0x40, align=16)
                sid = intern_sym(rk)
                vp_child = alloc_val(rv)
                s.write(node + 0x00, struct.pack('<Q', old_first))
                s.write(node + 0x08, struct.pack('<H6x', sid))
                s.write(node + 0x10, struct.pack('<Q', vp_child))
                s.write(head, struct.pack('<Q', node))
            s.write(vobj + 0x00, struct.pack('<QQ', MODULE_BASE + prof.vt_reactive, 1))
            s.write(vobj + 0x10, struct.pack('<QQQQ', bkt_arr, nbkts, 0, len(mapping)))
            return vobj
        vobj = s.alloc(0x40, align=16)
        if isinstance(val, bool):
            s.write(vobj, struct.pack('<QQQ', MODULE_BASE + prof.vt_bool, 1, 1 if val else 0))
        elif isinstance(val, int):
            s.write(vobj, struct.pack('<QQq', MODULE_BASE + prof.vt_i32, 1, val))
        elif isinstance(val, str):
            raw = val.encode('utf-8') + b'\x00'
            fstr = s.alloc(max(0x200, 0x20 + len(raw)), align=16)
            s.write(fstr, struct.pack('<QQI', len(val.encode('utf-8')), len(val.encode('utf-8')) + 1, 1) + raw)
            s.write(vobj, struct.pack('<QQQ', MODULE_BASE + prof.vt_str, 1, fstr))
        else:
            raise TypeError(val)
        return vobj

    node_records: dict[int, list[int]] = {}
    next_slot = [0]

    def add_node(parent: int, name: str, node_type: int, val=None) -> int:
        idx = next_slot[0]
        next_slot[0] += sparse_stride
        assert idx < nodes_cap
        sid = intern_sym(name)
        vp = alloc_val(val) if (node_type == 1 and val is not None) else 0
        hv = 1 if (node_type == 1 and val is not None) else 0
        rec = [parent, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, sid, node_type, 1, vp, hv]
        node_records[idx] = rec
        if parent != 0xFFFFFFFF:
            old_first = node_records[parent][1]
            rec[2] = old_first
            if old_first != 0xFFFFFFFF:
                node_records[old_first][3] = idx
            node_records[parent][1] = idx
        return idx

    def populate(parent: int, mapping: dict) -> None:
        for k, v in mapping.items():
            if isinstance(v, dict):
                c = add_node(parent, k, 0)
                populate(c, v)
            else:
                add_node(parent, k, 1, v)

    root = add_node(0xFFFFFFFF, '', 0)
    populate(root, tree)

    for idx, (p, fc, ns, ps, sid, nt, gen, vp, hv) in node_records.items():
        s.write(nodes_ptr + idx * 48, struct.pack('<4IHBB4xQQQ', p, fc, ns, ps, sid, nt, gen, vp, hv, 0))

    s.write(real_ds + 0x00, struct.pack('<Q', MODULE_BASE + prof.vtable_rva))
    s.write(real_ds + 0x18, struct.pack('<QQQI', nodes_cap, len(node_records), nodes_ptr, root))
    s.write(real_ds + 0x108 + 0x10, struct.pack('<QQQQQ', 16, st_start, st_start + st_cap, st_cap, st_base))
    s.write(real_ds + 0x108 + 0x42, struct.pack('<H', len(sym_to_id)))

    game = {'pid': 46132, 'creation': '134000000000000000', 'build_id': BUILD_ID}
    helpers = {
        'nodes_ptr': nodes_ptr,
        'real_ds': real_ds,
        'root': root,
        'node_records': node_records,
        'next_slot': next_slot,
        'add_node': add_node,
        'alloc_val': alloc_val,
        'intern_sym': intern_sym,
        'sym_to_id': sym_to_id,
        'st_base': st_base,
    }
    return s, game, helpers


class DataStorePerfTests(unittest.TestCase):
    def test_lazy_node_table_avoids_16384_eager_unpack_and_preserves_mapping(self) -> None:
        s, game, _ = _build_datastore_fixture(
            {
                'gameState': {'isOnline': True, 'isSupercruise': False, 'platform': 'PC'},
                'PlayerData': {'commanderName': 'SHELDON IM', 'credits': 123456},
            },
            nodes_cap=16384,
        )
        ds = DataStoreBridge()
        res = ds.read_subtrees_with_capture(s, game, [('/gameState', 2, 64)])
        self.assertIsNotNone(res)
        assert res is not None
        roots, trees, capture = res
        self.assertEqual(set(roots), {'gameState', 'PlayerData'})
        self.assertEqual(trees['/gameState'], {'isOnline': True, 'isSupercruise': False, 'platform': 'PC'})

        lazy_nodes = capture[2]
        self.assertLess(lazy_nodes.unpacked_count, 32)
        self.assertIn(0, lazy_nodes)
        self.assertIsNotNone(lazy_nodes.get(0))
        self.assertIsNone(lazy_nodes.get(16383))
        self.assertNotIn(True, lazy_nodes)

    def test_incremental_refresh_uses_read_batch_for_small_steady_state_and_falls_back(self) -> None:
        # Use sparse_stride=3 so visited indices are non-adjacent and never merged across gaps.
        s, game, helpers = _build_datastore_fixture(
            {
                'gameState': {'isOnline': True, 'isSupercruise': False, 'platform': 'PC'},
                'PlayerData': {'credits': 1000, 'rank': 4},
            },
            nodes_cap=16384,
            sparse_stride=3,
        )
        ds = DataStoreBridge()

        # Call 1: cold full 768 KiB capture
        res1 = ds.read_subtrees(s, game, [('/gameState', 2, 64), ('/PlayerData', 2, 64)])
        self.assertIsNotNone(res1)
        assert res1 is not None
        self.assertEqual(res1[1]['/PlayerData']['credits'], 1000)
        self.assertGreater(len(ds._incr_indices), 0)
        self.assertLessEqual(len(ds._incr_indices), 160)

        # Mutate PlayerData.credits ValueObject pointer in-place for Call 2
        credits_idx = next(
            idx for idx, rec in helpers['node_records'].items()
            if rec[4] == helpers['sym_to_id']['credits']
        )
        new_vp = helpers['alloc_val'](9999)
        helpers['node_records'][credits_idx][7] = new_vp
        s.write(helpers['nodes_ptr'] + credits_idx * 48 + 0x18, struct.pack('<Q', new_vp))

        s.reset_counts()
        with patch.object(ds, '_capture_node_table', side_effect=AssertionError('must not full-capture in steady state')):
            res2 = ds.read_subtrees(s, game, [('/gameState', 2, 64), ('/PlayerData', 2, 64)])
        self.assertIsNotNone(res2)
        assert res2 is not None
        self.assertEqual(res2[1]['/PlayerData']['credits'], 9999)
        # Incremental refresh read only the sparse 48-byte node slots (zero non-adjacent gap merges!)
        node_table_batch_reqs = [
            req for batch in s.batch_calls for req in batch
            if req[2] == helpers['real_ds'] + 0x28 and req[3] == helpers['nodes_ptr']
        ]
        self.assertTrue(node_table_batch_reqs)
        for addr, sz, _oslot, _eown, _span in node_table_batch_reqs:
            self.assertEqual(sz, 48)
            self.assertIn((addr - helpers['nodes_ptr']) // 48, ds._incr_indices)
        # Verify unvisited gap bytes were never requested
        total_node_bytes_read = sum(sz for _, sz, _, _, _ in node_table_batch_reqs)
        self.assertEqual(total_node_bytes_read, len(ds._incr_indices) * 48)

        # Call 3: link a brand-new unseen node index into /gameState -> automatic full-capture fallback
        gs_idx = next(
            idx for idx, rec in helpers['node_records'].items()
            if rec[4] == helpers['sym_to_id']['gameState']
        )
        new_idx = helpers['add_node'](gs_idx, 'isDocked', 1, True)
        helpers['node_records'][new_idx]
        s.write(helpers['nodes_ptr'] + gs_idx * 48, struct.pack('<4IHBB4xQQQ', *helpers['node_records'][gs_idx], 0))
        s.write(helpers['nodes_ptr'] + new_idx * 48, struct.pack('<4IHBB4xQQQ', *helpers['node_records'][new_idx], 0))
        s.write(helpers['real_ds'] + 0x108 + 0x42, struct.pack('<H', len(helpers['sym_to_id'])))

        orig_capture = ds._capture_node_table
        fallback_calls = [0]

        def _counting_capture(sess, hdr):
            fallback_calls[0] += 1
            return orig_capture(sess, hdr)

        with patch.object(ds, '_capture_node_table', side_effect=_counting_capture):
            res3 = ds.read_subtrees(s, game, [('/gameState', 2, 64), ('/PlayerData', 2, 64)])
        self.assertIsNotNone(res3)
        assert res3 is not None
        self.assertEqual(fallback_calls[0], 1)
        self.assertTrue(res3[1]['/gameState']['isDocked'])

    def test_large_subtree_over_160_visited_disables_incremental_mode(self) -> None:
        big_props = {f'k{i}': i for i in range(170)}
        s, game, _ = _build_datastore_fixture({'Bulk': big_props}, nodes_cap=512)
        ds = DataStoreBridge()
        res1 = ds.read_subtrees(s, game, [('/Bulk', 2, 512)])
        self.assertIsNotNone(res1)
        self.assertEqual(ds._incr_indices, ())

        orig_capture = ds._capture_node_table
        capture_calls = [0]

        def _counting_capture(sess, hdr):
            capture_calls[0] += 1
            return orig_capture(sess, hdr)

        with patch.object(ds, '_capture_node_table', side_effect=_counting_capture):
            res2 = ds.read_subtrees(s, game, [('/Bulk', 2, 512)])
        self.assertIsNotNone(res2)
        self.assertEqual(capture_calls[0], 1)

    def test_batched_list_reactive_and_long_strings_match_serial_and_fallback(self) -> None:
        long_a = 'A' * 160
        long_b = 'B' * 220
        long_c = 'C' * 190
        tree = {
            'MissionBoard': {
                'objectives': [long_a, long_b, 'Short item', 42, True],
                'rewardSummary': ('__reactive__', {
                    **{f'key_{i}': f'val_{i}' for i in range(12)},
                    'longDesc': long_c,
                    'nestedList': ['x', long_a],
                }),
            },
        }
        s_batch, game_b, _ = _build_datastore_fixture(tree, nodes_cap=256, supports_read_batch=True)
        s_serial, game_s, _ = _build_datastore_fixture(tree, nodes_cap=256, supports_read_batch=False)

        ds_b = DataStoreBridge()
        ds_s = DataStoreBridge()

        out_b = ds_b.read_subtrees(s_batch, game_b, [('/MissionBoard', 4, 256)])
        out_s = ds_s.read_subtrees(s_serial, game_s, [('/MissionBoard', 4, 256)])
        self.assertIsNotNone(out_b)
        self.assertIsNotNone(out_s)
        assert out_b is not None and out_s is not None
        self.assertEqual(out_b[1], out_s[1])
        self.assertEqual(out_b[1]['/MissionBoard']['objectives'], [long_a, long_b, 'Short item', 42, True])
        self.assertEqual(out_b[1]['/MissionBoard']['rewardSummary']['longDesc'], long_c)
        self.assertEqual(out_b[1]['/MissionBoard']['rewardSummary']['nestedList'], ['x', long_a])

        # Batched session must execute far fewer serial reads than serial session
        self.assertGreater(len(s_batch.batch_calls), 0)
        self.assertLess(len(s_batch.read_calls) + len(s_batch.batch_calls), len(s_serial.read_calls))

        # Verify batch error fallback still decodes accurately
        s_batch.fail_next_batch = True
        ds_fb = DataStoreBridge()
        out_fb = ds_fb.read_subtrees(s_batch, game_b, [('/MissionBoard', 4, 256)])
        self.assertIsNotNone(out_fb)
        assert out_fb is not None
        self.assertEqual(out_fb[1], out_s[1])

    def test_batch_line_budget_3960_chunks_long_address_requests(self) -> None:
        # 64 items with long 64-bit addresses can approach 3960 chars; enforce split before >3960
        from native.core.memory import _batch_chunks

        sess = SimpleNamespace(
            max_read_batch_items=64,
            effective_max_batch_bytes=262144,
            max_read_batch_line_chars=3960,
        )
        reqs = [
            (0x7FFFFFFF0000 + i * 64, 48, 0x7FFFFFFF8000, 0x7FFFFFFF0000, 0x100000)
            for i in range(120)
        ]
        chunks = _batch_chunks(sess, reqs)
        self.assertGreaterEqual(len(chunks), 2)
        for ch in chunks:
            self.assertLessEqual(len(ch), 64)
            line = 'read_batch ' + ' '.join(
                f'{a:#x}:{sz}:{oslot:#x}:{eown:#x}:{sp:#x}' for a, sz, oslot, eown, sp in ch
            )
            self.assertLessEqual(len(line), 3960)


class NativeClientPipeBufferingTests(unittest.TestCase):
    def test_native_session_uses_64k_pipe_and_stdin_only_lf_reconfigure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            binary = Path(tmpdir) / 'fixture.exe'
            binary.write_bytes(b'stub')
            session = NativeReadSession(
                binary, {'pid': 42, 'path': str(binary), 'creation': 1}, 'a' * 64,
                output=None, timeout=1, binary=False,
            )
            identity_row = json.dumps({
                'schema': 1, 'source': 'native', 'kind': 'native_identity',
                'payload': {'pid': 42, 'creation_filetime': '1', 'image_sha256': 'a' * 64, 'module_base': '0x140000000'},
            }) + '\n'
            ready_row = json.dumps({
                'schema': 1, 'source': 'native', 'kind': 'native_server_ready',
                'payload': {'packet_protocol': 1},
            }) + '\n'

            stdin_raw = io.BytesIO()
            stdin_wrapper = io.TextIOWrapper(stdin_raw, encoding='utf-8', errors='strict', line_buffering=True)
            stdout_raw = io.BytesIO((identity_row + ready_row).replace('\n', '\r\n').encode('utf-8'))
            stdout_wrapper = io.TextIOWrapper(stdout_raw, encoding='utf-8', errors='strict')
            fake_child = SimpleNamespace(
                pid=777,
                stdin=stdin_wrapper,
                stdout=stdout_wrapper,
                poll=Mock(return_value=0),
                wait=Mock(return_value=0),
                terminate=Mock(),
            )
            with patch.object(native_client, 'same_process', return_value=True), \
                 patch.object(native_client, 'process_identity', return_value={'pid': 777, 'creation': 9}), \
                 patch.object(native_client.subprocess, 'Popen', return_value=fake_child) as popen:
                with session:
                    self.assertFalse(stdin_wrapper.line_buffering)
                    self.assertEqual(stdin_wrapper.newlines, None)
                    stdin_wrapper.write('read 1 2 3 4 5\n')
                    stdin_wrapper.flush()
                    self.assertEqual(stdin_raw.getvalue(), b'read 1 2 3 4 5\n')
                    # stdout keeps universal newline translation so \r\n never leaks '\r'
                    self.assertEqual(stdout_wrapper.newlines, '\r\n')
            self.assertEqual(popen.call_args.kwargs['bufsize'], 65536)
            self.assertIs(popen.call_args.kwargs['text'], True)
            self.assertEqual(popen.call_args.kwargs['encoding'], 'utf-8')
            self.assertEqual(popen.call_args.kwargs['errors'], 'strict')

    def test_native_session_binary_mode_uses_raw_pipes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            binary = Path(tmpdir) / 'fixture.exe'
            binary.write_bytes(b'stub')
            session = NativeReadSession(
                binary, {'pid': 42, 'path': str(binary), 'creation': 1}, 'a' * 64,
                output=None, timeout=1,
            )
            identity_row = json.dumps({
                'schema': 1, 'source': 'native', 'kind': 'native_identity',
                'payload': {'pid': 42, 'creation_filetime': '1', 'image_sha256': 'a' * 64, 'module_base': '0x140000000'},
            }).encode('utf-8') + b'\n'
            ready_row = json.dumps({
                'schema': 1, 'source': 'native', 'kind': 'native_server_ready',
                'payload': {'packet_protocol': 1, 'binary_protocol': 1},
            }).encode('utf-8') + b'\n'
            bin_ready_row = json.dumps({
                'schema': 1, 'source': 'native', 'kind': 'native_binary_ready',
                'payload': {'binary_protocol': 1},
            }).encode('utf-8') + b'\n'

            stdin_raw = io.BytesIO()
            stdout_raw = io.BytesIO(identity_row + ready_row + bin_ready_row)
            fake_child = SimpleNamespace(
                pid=777,
                stdin=stdin_raw,
                stdout=stdout_raw,
                poll=Mock(return_value=0),
                wait=Mock(return_value=0),
                terminate=Mock(),
            )
            env_without_text = {k: v for k, v in os.environ.items() if k != 'ELITE_ACCESS_COLLECTOR_TEXT'}
            with patch.dict(os.environ, env_without_text, clear=True), \
                 patch.object(native_client, 'same_process', return_value=True), \
                 patch.object(native_client, 'process_identity', return_value={'pid': 777, 'creation': 9}), \
                 patch.object(native_client.subprocess, 'Popen', return_value=fake_child) as popen:
                with session:
                    self.assertTrue(session.binary_active)
                    self.assertEqual(stdin_raw.getvalue(), b'binary 1\n')
            self.assertIs(popen.call_args.kwargs['text'], False)
            self.assertEqual(popen.call_args.kwargs['bufsize'], 65536)

    def test_real_windows_pipe_64k_buffered_io_and_crlf_stdout_decoding(self) -> None:
        child_code = (
            'import sys; '
            'data = sys.stdin.buffer.read(len(b"ping\\n")); '
            'sys.stdout.buffer.write(b"{\\"ok\\":true,\\"n\\":1}\\r\\n"); '
            'sys.stdout.buffer.flush(); '
            'sys.stderr.buffer.write(data)'
        )
        proc = subprocess.Popen(
            [sys.executable, '-c', child_code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            errors='strict',
            bufsize=65536,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        try:
            assert isinstance(proc.stdin, io.TextIOWrapper)
            assert isinstance(proc.stdout, io.TextIOWrapper)
            proc.stdin.reconfigure(newline='\n', line_buffering=False)
            self.assertIsInstance(proc.stdin.buffer, io.BufferedWriter)
            self.assertIsInstance(proc.stdout.buffer, io.BufferedReader)
            self.assertFalse(proc.stdin.line_buffering)

            proc.stdin.write('ping\n')
            proc.stdin.flush()
            line = proc.stdout.readline()
            self.assertEqual(line, '{"ok":true,"n":1}\n')
            self.assertNotIn('\r', line)
            proc.stdin.close()
            stderr_bytes = proc.stderr.read()
            self.assertEqual(stderr_bytes, 'ping\n')
            proc.stdout.close()
            proc.stderr.close()
            proc.wait(timeout=5)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream and not stream.closed:
                    stream.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


if __name__ == '__main__':
    unittest.main()
