"""Serial bounded read protocol for the owned native research collector."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import queue
import struct
import subprocess
import threading
from typing import Callable

from .windows import process_identity, same_process


def integer(value, low=0, high=0x7FFFFFFFFFFF):
    if isinstance(value, bool):
        raise ValueError('정수 필드에 boolean을 사용할 수 없습니다.')
    result = int(value, 0) if isinstance(value, str) else int(value)
    if isinstance(value, float) or not low <= result <= high:
        raise ValueError('허용된 정수 범위를 벗어났습니다.')
    return result


_RAW_PACKET_LOG_CHARS = 16 * 1024  # At most 64 KiB of pending UTF-8 text.
_MAX_COLLECTOR_LINE_CHARS = 1048576  # Accommodates full 256 KiB read_batch hex payloads plus JSON envelope.
_PENDING_PACKET_ROWS = (
    'native_pending_sample',
    'native_pending_module_sample',
    'native_pending_object_snapshot',
    'native_pending_batch_sample',
    'native_pending_module_batch_sample',
    'native_pending_object_batch',
    'native_pending_batch_soft_sample',
    'native_pending_chase',
    'native_pending_walk_list',
)

BIN_MAGIC = 0x42414445
BIN_MAX_BODY = 16 * 1024 * 1024
BIN_HDR_STRUCT = struct.Struct('<IHHII')
BIN_OK_SUB_STRUCT = struct.Struct('<QQQI')
BIN_BEGIN_RSP_STRUCT = struct.Struct('<II')
BIN_END_RSP_STRUCT = struct.Struct('<IIIQIIIII')
BIN_READ_REQ_STRUCT = struct.Struct('<QIQQI')
BIN_READ_RSP_STRUCT = struct.Struct('<QIQQ')
BIN_MOD_REQ_STRUCT = struct.Struct('<QI')
BIN_SCAN_REQ_STRUCT = struct.Struct('<QIIBQ')
BIN_SCAN_RSP_STRUCT = struct.Struct('<QQQQH')
BIN_DISCARD_RSP_STRUCT = struct.Struct('<QIQQBQQQBIH')
BIN_ERR_RSP_STRUCT = struct.Struct('<BIQQH')
BIN_STOP_RSP_STRUCT = struct.Struct('<QQ')
BIN_METRICS_RSP_STRUCT = struct.Struct('<QI')
BIN_OBJ_HDR_STRUCT = struct.Struct('<BQQ')
BIN_OBJ_FLD_STRUCT = struct.Struct('<IIBB')
BIN_WALK_HDR_STRUCT = struct.Struct('<IIH')
BIN_WALK_NODE_STRUCT = struct.Struct('<QQQI')
BIN_BUNDLE_END_STRUCT = struct.Struct('<IIIQIIIIIH')
BIN_BUNDLE_SUB_STRUCT = struct.Struct('<HIQI')

OP_QUIT = 0x0001
OP_BEGIN = 0x0002
OP_END = 0x0003
OP_DISCARD = 0x0004
OP_READ = 0x0010
OP_READ_BATCH = 0x0011
OP_MODULE = 0x0012
OP_OBJECT_BATCH = 0x0013
OP_CHASE = 0x0020
OP_WALK_LIST = 0x0021
OP_BUNDLE = 0x0022
OP_SCAN_VTABLE = 0x0030

RSP_OK = 0x8000
RSP_DISCARDED = 0x8001
RSP_ERROR = 0x8002
RSP_SERVER_STOPPED = 0x8003
RSP_METRICS = 0x8004

FLAG_FAST = 0x0001
FLAG_SOFT = 0x0002
FLAG_SINGLE_READ = 0x0004
FLAG_HAS_VAR_BINDINGS = 0x0008
FLAG_BATCH = 0x0010

META_FAST = 0x0001
META_SINGLE_READ = 0x0002
META_SOFT = 0x0004
META_BATCH = 0x0008
META_MAIN_IMAGE_VERIFIED = 0x0010
META_OWNER_ANCHOR_CHECKED = 0x0020
META_TORN_POSSIBLE = 0x0040
META_DOUBLE_READ_EQUAL = 0x0080
META_VALIDATED = 0x0100
META_TRUNCATED = 0x0200
META_COMPLETE = 0x0400
META_VTABLE_CHECKED = 0x0800


def pack_binary_frame(opcode: int, flags: int, command_id: int, body: bytes = b'') -> bytes:
    header = BIN_HDR_STRUCT.pack(BIN_MAGIC, opcode, flags, command_id, len(body))
    return header + body if body else header


class NativeReadError(RuntimeError):
    pass


def _reject_json_constant(value):
    raise ValueError(value)


def _read_exact(stream, count: int) -> bytes | None:
    chunks = []
    remaining = count
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            if remaining == count:
                return None
            raise NativeReadError('collector_binary_truncated')
        chunks.append(chunk)
        remaining -= len(chunk)
    return chunks[0] if len(chunks) == 1 else b''.join(chunks)


def _to_jsonable_audit_value(val):
    if isinstance(val, (bytes, bytearray, memoryview)):
        return bytes(val).hex()
    if isinstance(val, dict):
        out = {}
        for k, v in val.items():
            if k == 'bytes':
                out['bytes_hex'] = bytes(v).hex()
            elif k == 'items_bytes':
                out['items'] = [bytes(x).hex() for x in v]
            elif k == 'first_bytes':
                out['first_hex'] = bytes(v).hex()
            elif k == 'second_bytes':
                out['second_hex'] = bytes(v).hex()
            else:
                out[k] = _to_jsonable_audit_value(v)
        return out
    if isinstance(val, list):
        return [_to_jsonable_audit_value(x) for x in val]
    if isinstance(val, tuple):
        if len(val) == 2 and isinstance(val[0], bool):
            ok, inner = val
            if ok and isinstance(inner, (bytes, bytearray)):
                return {'ok': True, 'bytes_hex': bytes(inner).hex()}
            if not ok and isinstance(inner, str):
                return {'ok': False, 'error': inner}
        return [_to_jsonable_audit_value(x) for x in val]
    return val


def _reconstruct_audit_jsonl(item: dict) -> str:
    record = {
        'schema': item.get('schema', 1),
        'source': item.get('source', 'native'),
        'kind': item.get('kind'),
        'observed_at': item.get('observed_at') or datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z',
        'qpc_ns': item.get('qpc_ns', 0),
        'payload': _to_jsonable_audit_value(item.get('payload', {})),
    }
    return json.dumps(record, separators=(',', ':'), ensure_ascii=True) + '\n'


class NativeReadSession:
    def __init__(self, binary_path: Path, game: dict, build_id: str, *, output: Path | None = None,
                 observer: Callable[[dict], None] | None = None, timeout: float = 10,
                 metrics: bool = True, binary: bool = True):
        self.binary, self.game, self.build_id = binary_path.resolve(strict=True), game, build_id
        if not math.isfinite(timeout) or not 0 < timeout <= 60:
            raise ValueError('collector timeout must be finite, positive and at most 60 seconds')
        if not isinstance(metrics, bool):
            raise TypeError('collector metrics flag must be a bool')
        if not isinstance(binary, bool):
            raise TypeError('collector binary flag must be a bool')
        self.output, self.observer, self.timeout, self.metrics = output, observer, timeout, metrics
        self._binary_param = binary
        self._binary_active = False
        self._module_size = None
        self._game_creation_str = str(self.game['creation'])
        self.log = None
        self.errors = None
        self.child = None
        self.command_id = 0
        self.messages = queue.Queue()
        self.identity = None
        self.server_greeting = None
        self.lock = threading.Lock()
        self.closed = False
        self.connection_failed = False
        self._buffered_raw_chars = None

    @property
    def binary_active(self) -> bool:
        return self._binary_active

    def _greeting(self):
        greeting = getattr(self, 'server_greeting', None)
        return greeting if type(greeting) is dict else None

    @property
    def supports_binary(self) -> bool:
        greeting = self._greeting()
        return greeting is not None and greeting.get('binary_protocol') == 1

    @property
    def effective_max_read_size(self) -> int:
        greeting = self._greeting()
        val = greeting.get('max_read_size') if greeting is not None else None
        if type(val) is int and val > 0:
            return max(4096, min(val, 65536))
        return 4096

    @property
    def effective_max_owner_span(self) -> int:
        greeting = self._greeting()
        val = greeting.get('max_owner_span') if greeting is not None else None
        if type(val) is int and val > 0:
            return max(1048576, min(val, 67108864))
        return 1048576

    def _decode_ok_subpayload(self, req_opcode: int, packet_id: int, cap_ns: int,
                              meta_flags: int, mv: memoryview, pos: int) -> tuple[str, dict, int]:
        fast = bool(meta_flags & META_FAST)
        mapping_val = 'packet_rpm_anchors_fast_v1' if fast else 'packet_observed_pages_ranges_end_pending_v3'
        base_id = {
            'pid': self.game['pid'],
            'creation_filetime': self._game_creation_str,
            'build_id': self.build_id,
        }
        if packet_id and req_opcode not in (OP_END, OP_BUNDLE):
            pending_fields = {
                'packet_id': packet_id,
                'pending': True,
                'validated': False,
                'product_eligible': False,
                'aba_excluded': False,
                'mapping_validation': mapping_val,
                'atomic_snapshot': False,
                'object_lifetime': 'unproven',
                'runtime_semantics': None,
            }
        else:
            pending_fields = {}

        if req_opcode == OP_BEGIN:
            max_c, max_m = BIN_BEGIN_RSP_STRUCT.unpack_from(mv, pos)
            pos += BIN_BEGIN_RSP_STRUCT.size
            payload = {**base_id, 'max_commands': max_c, 'max_elapsed_ms': max_m, **pending_fields}
            return 'native_packet_started', payload, pos

        if req_opcode == OP_END:
            cmds, fcmd, lcmd, el_ms, mp, mir, mps, meq, anch = BIN_END_RSP_STRUCT.unpack_from(mv, pos)
            pos += BIN_END_RSP_STRUCT.size
            end_map = 'packet_rpm_anchors_fast_v1' if fast else 'packet_observed_pages_initial_ranges_and_end_v3'
            payload = {
                **base_id,
                'packet_id': packet_id,
                'commands': cmds,
                'first_command_id': fcmd,
                'last_command_id': lcmd,
                'elapsed_ms': el_ms,
                'capture_window_ns': cap_ns,
                'mapping_pages': mp,
                'mapping_initial_ranges': mir,
                'mapping_page_size': mps,
                'mapping_end_queries': meq,
                'anchors': anch,
                'pending': False,
                'validated': True,
                'mapping_validation': end_map,
                'anchor_validation': 'per_request_and_end',
                'identity_and_file_verified_at_end': True,
                'product_eligible': False,
                'atomic_snapshot': False,
                'aba_excluded': False,
                'object_lifetime': 'unproven',
                'runtime_semantics': None,
            }
            return 'native_packet_finished', payload, pos

        if req_opcode == OP_READ:
            addr, sz, slot, owner = BIN_READ_RSP_STRUCT.unpack_from(mv, pos)
            pos += BIN_READ_RSP_STRUCT.size
            raw = bytes(mv[pos:pos + sz])
            pos += sz
            kind = 'native_pending_sample' if packet_id else 'native_sample'
            payload = {
                **base_id,
                'address': addr,
                'size': sz,
                'capture_window_ns': cap_ns,
                'bytes': raw,
                'owner_address': slot,
                'expected_owner': owner,
                'owner_anchor_checked': bool(meta_flags & META_OWNER_ANCHOR_CHECKED),
                'double_read_equal': bool(meta_flags & META_DOUBLE_READ_EQUAL),
                'object_lifetime': 'unproven',
                'runtime_semantics': None,
                **pending_fields,
            }
            if meta_flags & META_SINGLE_READ:
                payload['single_read'] = True
                payload['torn_read_possible'] = bool(meta_flags & META_TORN_POSSIBLE)
            return kind, payload, pos

        if req_opcode == OP_READ_BATCH:
            cnt = struct.unpack_from('<H', mv, pos)[0]
            pos += 2
            if meta_flags & META_SOFT:
                items = []
                for _ in range(cnt):
                    ok = mv[pos] != 0
                    pos += 1
                    if ok:
                        sz = struct.unpack_from('<I', mv, pos)[0]
                        pos += 4
                        items.append((True, bytes(mv[pos:pos + sz])))
                        pos += sz
                    else:
                        elen = struct.unpack_from('<H', mv, pos)[0]
                        pos += 2
                        err = bytes(mv[pos:pos + elen]).decode('utf-8')
                        pos += elen
                        items.append((False, err))
                payload = {
                    **base_id,
                    'count': cnt,
                    'capture_window_ns': cap_ns,
                    'items': items,
                    'double_read_equal': bool(meta_flags & META_DOUBLE_READ_EQUAL),
                    'owner_anchor_checked': bool(meta_flags & META_OWNER_ANCHOR_CHECKED),
                    'object_lifetime': 'unproven',
                    'runtime_semantics': None,
                    **pending_fields,
                }
                return 'native_pending_batch_soft_sample', payload, pos
            items_bytes = []
            for _ in range(cnt):
                sz = struct.unpack_from('<I', mv, pos)[0]
                pos += 4
                items_bytes.append(bytes(mv[pos:pos + sz]))
                pos += sz
            payload = {
                **base_id,
                'count': cnt,
                'capture_window_ns': cap_ns,
                'items_bytes': items_bytes,
                'double_read_equal': bool(meta_flags & META_DOUBLE_READ_EQUAL),
                'owner_anchor_checked': bool(meta_flags & META_OWNER_ANCHOR_CHECKED),
                'object_lifetime': 'unproven',
                'runtime_semantics': None,
                **pending_fields,
            }
            if meta_flags & META_SINGLE_READ:
                payload['single_read'] = True
                payload['torn_read_possible'] = bool(meta_flags & META_TORN_POSSIBLE)
            return 'native_pending_batch_sample', payload, pos

        if req_opcode == OP_MODULE:
            cnt = struct.unpack_from('<H', mv, pos)[0]
            pos += 2
            verified = bool(meta_flags & META_MAIN_IMAGE_VERIFIED)
            mode = 'virtual_query_page_ledger' if verified else 'startup_pe_bounds_only'
            mod_base = getattr(self, 'module_base', 0)
            mod_size = self._module_size
            if (meta_flags & META_BATCH) or cnt > 1:
                items_bytes = []
                for _ in range(cnt):
                    _rva, sz = BIN_MOD_REQ_STRUCT.unpack_from(mv, pos)
                    pos += BIN_MOD_REQ_STRUCT.size
                    items_bytes.append(bytes(mv[pos:pos + sz]))
                    pos += sz
                payload = {
                    **base_id,
                    'module_base': mod_base,
                    'module_size': mod_size,
                    'count': cnt,
                    'capture_window_ns': cap_ns,
                    'items_bytes': items_bytes,
                    'double_read_equal': bool(meta_flags & META_DOUBLE_READ_EQUAL),
                    'owner_anchor_checked': False,
                    'main_image_mapping_verified': verified,
                    'mapping_verification_mode': mode,
                    **pending_fields,
                }
                return 'native_pending_module_batch_sample', payload, pos
            rva, sz = BIN_MOD_REQ_STRUCT.unpack_from(mv, pos)
            pos += BIN_MOD_REQ_STRUCT.size
            raw = bytes(mv[pos:pos + sz])
            pos += sz
            payload = {
                **base_id,
                'module_base': mod_base,
                'module_size': mod_size,
                'rva': rva,
                'address': mod_base + rva,
                'size': sz,
                'capture_window_ns': cap_ns,
                'bytes': raw,
                'double_read_equal': bool(meta_flags & META_DOUBLE_READ_EQUAL),
                'owner_anchor_checked': False,
                'main_image_mapping_verified': verified,
                'mapping_verification_mode': mode,
                **pending_fields,
            }
            return 'native_pending_module_sample', payload, pos

        if req_opcode == OP_OBJECT_BATCH:
            cnt = struct.unpack_from('<H', mv, pos)[0]
            pos += 2
            is_batch = bool((meta_flags & META_BATCH) or (meta_flags & META_SOFT) or cnt > 1)
            decoded_items = []
            for _ in range(cnt):
                ok_b, obj_addr, vt_rva = BIN_OBJ_HDR_STRUCT.unpack_from(mv, pos)
                pos += BIN_OBJ_HDR_STRUCT.size
                if ok_b:
                    n_flds = struct.unpack_from('<H', mv, pos)[0]
                    pos += 2
                    flds = []
                    for _f in range(n_flds):
                        off, sz, stable_b, has_sec = BIN_OBJ_FLD_STRUCT.unpack_from(mv, pos)
                        pos += BIN_OBJ_FLD_STRUCT.size
                        first_b = bytes(mv[pos:pos + sz])
                        pos += sz
                        fld_dict = {
                            'offset': off,
                            'size': sz,
                            'stable': bool(stable_b),
                            'error': None,
                            'first_bytes': first_b,
                        }
                        if has_sec:
                            fld_dict['second_bytes'] = bytes(mv[pos:pos + sz])
                            pos += sz
                        flds.append(fld_dict)
                    decoded_items.append({
                        'ok': True,
                        'error': None,
                        'object_address': obj_addr,
                        'vtable_rva': vt_rva,
                        'fields': flds,
                    })
                else:
                    elen = struct.unpack_from('<H', mv, pos)[0]
                    pos += 2
                    err = bytes(mv[pos:pos + elen]).decode('utf-8')
                    pos += elen
                    decoded_items.append({'ok': False, 'error': err, 'fields': []})
            if is_batch:
                payload = {
                    **base_id,
                    'soft': bool(meta_flags & META_SOFT),
                    'count': cnt,
                    'capture_window_ns': cap_ns,
                    'items': decoded_items,
                    'vtable_checked_per_field': True,
                    'candidate_only': True,
                    'owner_proven': False,
                    **pending_fields,
                }
                return 'native_pending_object_batch', payload, pos
            single_obj = decoded_items[0]
            payload = {
                **base_id,
                'sample': 1,
                'capture_window_ns': cap_ns,
                'object_address': single_obj['object_address'],
                'vtable_rva': single_obj['vtable_rva'],
                'vtable_checked_per_field': True,
                'fields': single_obj['fields'],
                'candidate_only': True,
                'owner_proven': False,
                **pending_fields,
            }
            return 'native_pending_object_snapshot', payload, pos

        if req_opcode == OP_SCAN_VTABLE:
            vt_rva, scanned, el_ms, next_addr, h_cnt = BIN_SCAN_RSP_STRUCT.unpack_from(mv, pos)
            pos += BIN_SCAN_RSP_STRUCT.size
            hits = list(struct.unpack_from(f'<{h_cnt}Q', mv, pos)) if h_cnt else []
            pos += 8 * h_cnt
            payload = {
                **base_id,
                'vtable_rva': vt_rva,
                'scanned_bytes': scanned,
                'elapsed_ms': el_ms,
                'complete': bool(meta_flags & META_COMPLETE),
                'next_address': next_addr,
                'hits': hits,
                'hit_count': h_cnt,
                'runtime_semantics': None,
            }
            return 'native_vtable_scan', payload, pos

        if req_opcode == OP_CHASE:
            slen = struct.unpack_from('<H', mv, pos)[0]
            pos += 2
            stop_reason = bytes(mv[pos:pos + slen]).decode('utf-8')
            pos += slen
            h_cnt = struct.unpack_from('<H', mv, pos)[0]
            pos += 2
            hops = []
            for _ in range(h_cnt):
                h_addr, h_slot, c_cnt = struct.unpack_from('<QQH', mv, pos)
                pos += 18
                caps = []
                for _c in range(c_cnt):
                    clen = struct.unpack_from('<I', mv, pos)[0]
                    pos += 4
                    caps.append(bytes(mv[pos:pos + clen]))
                    pos += clen
                hops.append({'addr': h_addr, 'owner_slot': h_slot, 'captures': caps})
            payload = {
                **base_id,
                'stop_reason': stop_reason,
                'capture_window_ns': cap_ns,
                'double_read_equal': bool(meta_flags & META_DOUBLE_READ_EQUAL),
                'hops': hops,
                **pending_fields,
            }
            if meta_flags & META_SINGLE_READ:
                payload['single_read'] = True
                payload['torn_read_possible'] = bool(meta_flags & META_TORN_POSSIBLE)
            return 'native_pending_chase', payload, pos

        if req_opcode == OP_WALK_LIST:
            vis, emit_c, sr_len = BIN_WALK_HDR_STRUCT.unpack_from(mv, pos)
            pos += BIN_WALK_HDR_STRUCT.size
            stop_reason = bytes(mv[pos:pos + sr_len]).decode('utf-8')
            pos += sr_len
            am_len = struct.unpack_from('<H', mv, pos)[0]
            pos += 2
            anchor_mode = bytes(mv[pos:pos + am_len]).decode('utf-8')
            pos += am_len
            n_cnt = struct.unpack_from('<I', mv, pos)[0]
            pos += 4
            nodes = []
            for _ in range(n_cnt):
                n_addr, n_slot, n_next, d_len = BIN_WALK_NODE_STRUCT.unpack_from(mv, pos)
                pos += BIN_WALK_NODE_STRUCT.size
                data = bytes(mv[pos:pos + d_len])
                pos += d_len
                nodes.append({'addr': n_addr, 'owner_slot': n_slot, 'next': n_next, 'bytes': data})
            payload = {
                **base_id,
                'visited_count': vis,
                'emitted_count': emit_c,
                'stop_reason': stop_reason,
                'truncated': bool(meta_flags & META_TRUNCATED),
                'anchor_mode': anchor_mode,
                'capture_window_ns': cap_ns,
                'double_read_equal': True,
                'nodes': nodes,
                **pending_fields,
            }
            return 'native_pending_walk_list', payload, pos

        if req_opcode == OP_BUNDLE:
            cmds, fcmd, lcmd, el_ms, mp, mir, mps, meq, anch, op_cnt = BIN_BUNDLE_END_STRUCT.unpack_from(mv, pos)
            pos += BIN_BUNDLE_END_STRUCT.size
            results = []
            for _ in range(op_cnt):
                sub_op, sub_meta, sub_cap_ns, sub_len = BIN_BUNDLE_SUB_STRUCT.unpack_from(mv, pos)
                pos += BIN_BUNDLE_SUB_STRUCT.size
                sub_kind, sub_payload, end_sub = self._decode_ok_subpayload(
                    sub_op, packet_id, sub_cap_ns, sub_meta, mv, pos,
                )
                if end_sub != pos + sub_len:
                    raise NativeReadError('collector_binary_subpayload_length_mismatch')
                pos = end_sub
                results.append({'kind': sub_kind, 'payload': sub_payload})
            end_map = 'packet_rpm_anchors_fast_v1' if fast else 'packet_observed_pages_initial_ranges_and_end_v3'
            payload = {
                **base_id,
                'packet_id': packet_id,
                'commands': cmds,
                'first_command_id': fcmd,
                'last_command_id': lcmd,
                'elapsed_ms': el_ms,
                'capture_window_ns': cap_ns,
                'mapping_pages': mp,
                'mapping_initial_ranges': mir,
                'mapping_page_size': mps,
                'mapping_end_queries': meq,
                'anchors': anch,
                'pending': False,
                'validated': True,
                'mapping_validation': end_map,
                'anchor_validation': 'per_request_and_end',
                'identity_and_file_verified_at_end': True,
                'product_eligible': False,
                'atomic_snapshot': False,
                'aba_excluded': False,
                'object_lifetime': 'unproven',
                'runtime_semantics': None,
                'results': results,
            }
            return 'native_bundle_finished', payload, pos

        raise NativeReadError('collector_binary_unknown_opcode')

    def _decode_binary_frame(self, rsp_opcode: int, flags: int, cmd_id: int, body: bytes) -> dict:
        mv = memoryview(body)
        if rsp_opcode == RSP_OK:
            packet_id, qpc_ns, cap_ns, meta_flags = BIN_OK_SUB_STRUCT.unpack_from(mv, 0)
            kind, payload, end_pos = self._decode_ok_subpayload(
                flags, packet_id, cap_ns, meta_flags, mv, BIN_OK_SUB_STRUCT.size,
            )
            if end_pos != len(body):
                raise NativeReadError('collector_binary_trailing_bytes')
            payload['command_id'] = cmd_id
            return {'schema': 1, 'source': 'native', 'kind': kind, 'qpc_ns': qpc_ns, 'payload': payload}

        if rsp_opcode == RSP_DISCARDED:
            (packet_id, cmds, el_ms, qpc_ns, has_anc, slot, exp, obs,
             has_fop, fop_idx, rlen) = BIN_DISCARD_RSP_STRUCT.unpack_from(mv, 0)
            pos = BIN_DISCARD_RSP_STRUCT.size
            reason = bytes(mv[pos:pos + rlen]).decode('utf-8')
            payload = {
                'command_id': cmd_id,
                'pid': self.game['pid'],
                'creation_filetime': self._game_creation_str,
                'build_id': self.build_id,
                'packet_id': packet_id,
                'commands': cmds,
                'elapsed_ms': el_ms,
                'reason': reason,
                'packet_invalidated': True,
                'pending': False,
                'validated': False,
                'product_eligible': False,
                'atomic_snapshot': False,
                'aba_excluded': False,
                'runtime_semantics': None,
            }
            if has_anc:
                payload['anchor_mismatch'] = {
                    'phase': 'packet_end',
                    'owner_slot': hex(slot),
                    'expected_owner': hex(exp),
                    'observed_owner': hex(obs),
                }
            if has_fop:
                payload['failed_op_index'] = fop_idx
            return {'schema': 1, 'source': 'native', 'kind': 'native_packet_discarded', 'qpc_ns': qpc_ns, 'payload': payload}

        if rsp_opcode == RSP_ERROR:
            term, win32, packet_id, qpc_ns, rlen = BIN_ERR_RSP_STRUCT.unpack_from(mv, 0)
            pos = BIN_ERR_RSP_STRUCT.size
            reason = bytes(mv[pos:pos + rlen]).decode('utf-8')
            pos += rlen
            dlen = struct.unpack_from('<I', mv, pos)[0]
            pos += 4
            diag_raw = bytes(mv[pos:pos + dlen]).decode('utf-8') if dlen else ''
            payload = {
                'command_id': cmd_id,
                'reason': reason,
                'win32_error': win32,
                'terminal': bool(term),
                'runtime_semantics': None,
            }
            if packet_id:
                payload.update({
                    'packet_id': packet_id,
                    'packet_invalidated': True,
                    'pending': False,
                    'validated': False,
                    'product_eligible': False,
                    'atomic_snapshot': False,
                    'aba_excluded': False,
                })
            if diag_raw:
                payload['diagnostic'] = json.loads(diag_raw, parse_constant=_reject_json_constant)
            return {'schema': 1, 'source': 'native', 'kind': 'native_error', 'qpc_ns': qpc_ns, 'payload': payload}

        if rsp_opcode == RSP_SERVER_STOPPED:
            cmds, qpc_ns = BIN_STOP_RSP_STRUCT.unpack_from(mv, 0)
            return {
                'schema': 1,
                'source': 'native',
                'kind': 'native_server_stopped',
                'qpc_ns': qpc_ns,
                'payload': {'commands': cmds, 'runtime_semantics': None},
            }

        if rsp_opcode == RSP_METRICS:
            qpc_ns, jlen = BIN_METRICS_RSP_STRUCT.unpack_from(mv, 0)
            pos = BIN_METRICS_RSP_STRUCT.size
            jtext = bytes(mv[pos:pos + jlen]).decode('utf-8')
            return {
                'schema': 1,
                'source': 'native',
                'kind': 'native_metrics',
                'qpc_ns': qpc_ns,
                'payload': json.loads(jtext, parse_constant=_reject_json_constant),
            }

        raise NativeReadError('collector_binary_unknown_response')

    def _pump(self):
        try:
            if self._binary_active:
                stdout = self.child.stdout
                while True:
                    hdr = _read_exact(stdout, BIN_HDR_STRUCT.size)
                    if hdr is None:
                        break
                    magic, rsp_op, flags, cmd_id, body_len = BIN_HDR_STRUCT.unpack(hdr)
                    if magic != BIN_MAGIC or body_len > BIN_MAX_BODY:
                        self.messages.put(NativeReadError('collector_binary_frame_invalid'))
                        return
                    body = b'' if body_len == 0 else _read_exact(stdout, body_len)
                    if body is None:
                        self.messages.put(NativeReadError('collector_binary_truncated'))
                        return
                    self.messages.put(self._decode_binary_frame(rsp_op, flags, cmd_id, body))
            else:
                while True:
                    raw = self.child.stdout.readline(_MAX_COLLECTOR_LINE_CHARS + 1)
                    if not raw:
                        break
                    line = raw.decode('utf-8', errors='strict') if isinstance(raw, bytes) else raw
                    if len(line) > _MAX_COLLECTOR_LINE_CHARS or not line.endswith('\n'):
                        self.messages.put(NativeReadError('collector_line_invalid'))
                        return
                    self.messages.put(line)
        except (OSError, ValueError, UnicodeDecodeError, struct.error, NativeReadError) as error:
            self.messages.put(error)
        finally:
            self.messages.put(None)

    def _flush_packet_log(self):
        if self.log is None:
            self._buffered_raw_chars = 0
            return
        try:
            self.log.flush()
        except (OSError, ValueError) as error:
            self.connection_failed = True
            raise NativeReadError('collector_raw_packet_log_flush_failed') from error
        self._buffered_raw_chars = 0

    @contextmanager
    def _buffer_pending_raw_log(self):
        """The product reader opts in for a single owned packet at a time."""
        if (self._buffered_raw_chars is not None or self.closed or self.connection_failed
                or getattr(self, 'packet_id', None) is not None):
            raise NativeReadError('collector_raw_packet_log_unavailable')
        self._buffered_raw_chars = 0
        try:
            yield
        except BaseException as error:
            if self._buffered_raw_chars:
                try:
                    self._flush_packet_log()
                except NativeReadError as log_error:
                    error.add_note(str(log_error))
            raise
        else:
            if self._buffered_raw_chars:
                self._flush_packet_log()
        finally:
            self._buffered_raw_chars = None

    def _write_buffered_packet_row(self, line):
        if self.log is None:
            return
        size = len(line)
        if self._buffered_raw_chars and self._buffered_raw_chars + size > _RAW_PACKET_LOG_CHARS:
            self._flush_packet_log()
        self._buffered_raw_chars += size
        try:
            if self.log.write(line) != size:
                raise OSError('collector_raw_packet_log_short_write')
        except (OSError, ValueError) as error:
            self.connection_failed = True
            raise NativeReadError('collector_raw_packet_log_write_failed') from error

    def _parse_and_log_text_line(self, line: str, *, notify: bool = True) -> dict:
        buffered = self._buffered_raw_chars is not None
        if self.log is not None:
            if buffered:
                self._write_buffered_packet_row(line)
            else:
                self.log.write(line)
                self.log.flush()
        try:
            item = json.loads(line, parse_constant=_reject_json_constant)
            if not isinstance(item, dict) or item.get('schema') != 1 or item.get('source') != 'native' or not isinstance(item.get('payload'), dict):
                raise ValueError('invalid native record')
        except ValueError as error:
            self.connection_failed = True
            raise NativeReadError('collector_record_invalid') from error
        if buffered and (item.get('kind') not in _PENDING_PACKET_ROWS
                         or self._buffered_raw_chars >= _RAW_PACKET_LOG_CHARS):
            self._flush_packet_log()
        if notify and self.observer:
            self.observer(item)
        return item

    def _next(self):
        try:
            msg = self.messages.get(timeout=self.timeout)
        except queue.Empty as error:
            self.connection_failed = True
            raise NativeReadError('collector_timeout') from error
        if msg is None or isinstance(msg, Exception):
            self.connection_failed = True
            raise NativeReadError('collector_connection_closed') from msg if isinstance(msg, Exception) else None
        if isinstance(msg, dict):
            item = msg
            if self.log is not None:
                line = _reconstruct_audit_jsonl(item)
                buffered = self._buffered_raw_chars is not None
                if buffered:
                    self._write_buffered_packet_row(line)
                    if item.get('kind') not in _PENDING_PACKET_ROWS or self._buffered_raw_chars >= _RAW_PACKET_LOG_CHARS:
                        self._flush_packet_log()
                else:
                    self.log.write(line)
                    self.log.flush()
            if self.observer:
                self.observer(item)
            return item
        return self._parse_and_log_text_line(msg)

    def _read_startup_record(self, *, notify: bool = True) -> dict:
        raw = self.child.stdout.readline(_MAX_COLLECTOR_LINE_CHARS + 1)
        if not raw:
            self.connection_failed = True
            raise NativeReadError('collector_connection_closed')
        line = raw.decode('utf-8', errors='strict') if isinstance(raw, bytes) else raw
        if len(line) > _MAX_COLLECTOR_LINE_CHARS or not line.endswith('\n'):
            self.connection_failed = True
            raise NativeReadError('collector_line_invalid')
        return self._parse_and_log_text_line(line, notify=notify)

    def __enter__(self):
        if self.closed or self.child is not None:
            raise NativeReadError('collector_session_already_used')
        if not same_process(self.game):
            raise NativeReadError('game_identity_changed')
        self.digest = hashlib.sha256(self.binary.read_bytes()).hexdigest()
        if self.output is not None:
            self.output.parent.mkdir(parents=True, exist_ok=True)
            self.log = self.output.open('w', encoding='utf-8', newline='\n')
            self.errors = self.output.with_suffix('.stderr.txt').open('wb')
            stderr_target = self.errors
        else:
            self.log = None
            self.errors = None
            stderr_target = subprocess.DEVNULL
        command = [str(self.binary), '--pid', str(self.game['pid']), '--expected-path', self.game['path'],
                   '--expected-sha256', self.build_id, '--expected-creation', str(self.game['creation']), '--serve']
        if self.metrics:
            command.append('--metrics')
        want_binary = self._binary_param and os.environ.get('ELITE_ACCESS_COLLECTOR_TEXT') != '1'
        try:
            if want_binary:
                self.child = subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr_target,
                    text=False, bufsize=65536,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                )
            else:
                self.child = subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr_target,
                    text=True, encoding='utf-8', errors='strict', bufsize=65536,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                )
                if isinstance(self.child.stdin, io.TextIOWrapper):
                    self.child.stdin.reconfigure(newline='\n', line_buffering=False)
            self.identity = process_identity(self.child.pid)
            first = self._read_startup_record()
            payload = first['payload']
            if (first.get('kind') != 'native_identity' or payload.get('pid') != self.game['pid'] or
                    str(payload.get('creation_filetime')) != str(self.game['creation']) or payload.get('image_sha256') != self.build_id):
                raise NativeReadError('collector_identity_mismatch')
            self.module_base = int(payload['module_base'], 0)
            self._module_size = payload.get('module_size')
            ready = self._read_startup_record()
            if ready.get('kind') != 'native_server_ready':
                raise NativeReadError('collector_not_ready')
            self.server_greeting = ready['payload']
            if want_binary and self.server_greeting.get('binary_protocol') == 1:
                self.child.stdin.write(b'binary 1\n')
                self.child.stdin.flush()
                bin_ack = self._read_startup_record(notify=False)
                if bin_ack.get('kind') != 'native_binary_ready':
                    raise NativeReadError('collector_binary_handshake_failed')
                self._binary_active = True
            self.reader_thread = threading.Thread(target=self._pump, daemon=True)
            self.reader_thread.start()
            return self
        except Exception:
            self.close()
            raise

    def read(self, address: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
        values = [
            integer(address, 1),
            integer(size, 1, self.effective_max_read_size),
            integer(owner_slot, 1),
            integer(expected_owner, 1),
            integer(span, 1, self.effective_max_owner_span),
        ]
        if address < expected_owner or address + size > expected_owner + span:
            raise NativeReadError('outside_owner_span')
        with self.lock:
            if self.closed or self.child is None or self.child.poll() is not None:
                raise NativeReadError('collector_not_running')
            if self.connection_failed:
                raise NativeReadError('collector_connection_failed')
            self.command_id += 1
            try:
                if self._binary_active:
                    body = BIN_READ_REQ_STRUCT.pack(values[0], values[1], values[2], values[3], values[4])
                    self.child.stdin.write(pack_binary_frame(OP_READ, 0, self.command_id, body))
                    self.child.stdin.flush()
                else:
                    text_cmd = 'read ' + ' '.join(map(str, values)) + '\n'
                    self.child.stdin.write(
                        text_cmd.encode('ascii')
                        if isinstance(self.child.stdin, (io.BufferedIOBase, io.RawIOBase))
                        else text_cmd
                    )
                    self.child.stdin.flush()
            except (OSError, ValueError) as error:
                self.connection_failed = True
                raise NativeReadError('collector_write_failed') from error
            item = self._next()
            payload = item['payload']
            if payload.get('command_id') != self.command_id:
                self.connection_failed = True
                raise NativeReadError('collector_response_out_of_order')
            if item.get('kind') == 'native_error':
                self.connection_failed = payload.get('terminal') is True
                raise NativeReadError(payload.get('reason', 'native_error'))
            raw_addr = payload.get('address', '0')
            obs_addr = raw_addr if type(raw_addr) is int else int(raw_addr, 0)
            if (item.get('kind') != 'native_sample' or payload.get('pid') != self.game['pid'] or
                    str(payload.get('creation_filetime')) != str(self.game['creation']) or
                    payload.get('build_id') != self.build_id or obs_addr != address or
                    payload.get('size') != size or payload.get('double_read_equal') is not True or
                    payload.get('owner_anchor_checked') is not True):
                self.connection_failed = True
                raise NativeReadError('collector_sample_mismatch')
            if 'bytes' in payload:
                value = payload['bytes']
            else:
                try:
                    value = bytes.fromhex(payload['bytes_hex'])
                except (KeyError, ValueError, TypeError) as error:
                    self.connection_failed = True
                    raise NativeReadError('collector_bytes_invalid') from error
            if len(value) != size:
                self.connection_failed = True
                raise NativeReadError('collector_sample_incomplete')
            return value

    def close(self):
        self.closed = True
        child = self.child
        error = None
        try:
            if child is not None:
                if child.poll() is None:
                    try:
                        if child.stdin and not child.stdin.closed:
                            if self._binary_active:
                                child.stdin.write(pack_binary_frame(OP_QUIT, 0, 0))
                            elif isinstance(child.stdin, (io.BufferedIOBase, io.RawIOBase)):
                                child.stdin.write(b'quit\n')
                            else:
                                child.stdin.write('quit\n')
                            child.stdin.flush()
                        child.wait(timeout=3)
                    except (OSError, ValueError, subprocess.TimeoutExpired):
                        if child.poll() is None:
                            if not self.identity or not same_process(self.identity):
                                raise NativeReadError('collector_ownership_unconfirmed')
                            # Popen holds the originally created process handle.
                            # The PID check is evidence, never the kill target.
                            child.terminate()
                            try:
                                child.wait(timeout=3)
                            except subprocess.TimeoutExpired as cause:
                                raise NativeReadError('collector_termination_timeout') from cause
                if child.poll() is None:
                    raise NativeReadError('collector_still_running')
                reader = getattr(self, 'reader_thread', None)
                if reader:
                    reader.join(1)
                    if reader.is_alive():
                        raise NativeReadError('collector_reader_still_running')
                while not self.messages.empty():
                    message = self.messages.get_nowait()
                    if getattr(self, 'log', None) and not self.log.closed:
                        if isinstance(message, str):
                            self.log.write(message)
                        elif isinstance(message, dict):
                            self.log.write(_reconstruct_audit_jsonl(message))
                for pipe in (child.stdin, child.stdout):
                    if pipe and not pipe.closed:
                        pipe.close()
                self.child = None
        except Exception as caught:
            error = caught
            # Keep child/pipes for a retry. Closing stdout while _pump is
            # blocked inside readline can wait forever on its I/O lock.
        finally:
            for name in ('log', 'errors'):
                stream = getattr(self, name, None)
                if stream and not stream.closed:
                    stream.close()
        if error:
            raise error

    def __exit__(self, *_):
        self.close()
