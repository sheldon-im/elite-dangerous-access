"""Bounded research watch over a revalidated same-process menu read plan.

No input, game function calls, NVDA, trace append or product registration.
Old addresses describe requests, never current values. Pending collector bytes
remain provisional until the matching packet end validates mappings/anchors.
Even a successful packet is not an atomic snapshot or an ABA/lifetime proof.
"""
from __future__ import annotations

import argparse
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import struct
import sys
from threading import RLock
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT))
from elite_access.native_client import NativeReadError, NativeReadSession
from native.as3_catalog import decode_slot_rows
from native.current_menu_probe import (BUILD_ID, HEAD_FIELDS, HINT_NAMES, Limits,
    MenuPacket, PacketReads, VT, identity_key, number, require_current_state,
    state_key, u64, utc)


class PacketAnchorChanged(NativeReadError):
    """The collector discarded this packet and stayed ready for a new one."""

    def __init__(self, packet_id, reason='packet_anchor_changed_at_end'):
        super().__init__(reason)
        self.packet_id = packet_id
        self.reason = reason


class BatchWatchSession(NativeReadSession):
    """Private adapter: pending records never pass through the normal reader."""

    packet_id = None
    max_pipeline_reads = 16
    max_pipeline_bytes = 4096
    max_read_batch_items = 64
    max_read_batch_bytes = 32768
    max_read_batch_line_chars = 3960

    def __init__(self, *args, metrics: bool = True, **kwargs):
        super().__init__(*args, metrics=metrics, **kwargs)
        self.lock = RLock()
        self._pipelined = None
        self._game_creation_str = str(self.game['creation'])

    def _greeting(self):
        greeting = getattr(self, 'module_greeting', None)
        if type(greeting) is dict:
            return greeting
        greeting = getattr(self, 'server_greeting', None)
        return greeting if type(greeting) is dict else None

    @property
    def supports_read_batch(self):
        greeting = self._greeting()
        return greeting is not None and greeting.get('read_batch_protocol') == 1

    @property
    def supports_packet_discard(self):
        greeting = self._greeting()
        return greeting is not None and greeting.get('packet_discard') is True

    @property
    def supports_fast_packet(self):
        greeting = self._greeting()
        return greeting is not None and greeting.get('packet_fast_mode') is True

    @property
    def supports_vtable_scan(self):
        greeting = self._greeting()
        return greeting is not None and greeting.get('vtable_scan_protocol') == 1

    @property
    def effective_max_read_size(self) -> int:
        greeting = self._greeting()
        val = greeting.get('max_read_size') if greeting is not None else None
        return int(val) if type(val) is int and 4096 <= val <= 65536 else 4096

    @property
    def effective_max_owner_span(self) -> int:
        greeting = self._greeting()
        val = greeting.get('max_owner_span') if greeting is not None else None
        return int(val) if type(val) is int and 1048576 <= val <= 67108864 else 1048576

    @property
    def effective_max_batch_bytes(self) -> int:
        greeting = self._greeting()
        val = greeting.get('max_batch_bytes') if greeting is not None else None
        if type(val) is int and 32768 <= val <= 262144:
            return int(val)
        return int(self.max_read_batch_bytes)

    def _identity_matches(self, value):
        creation = getattr(self, '_game_creation_str', None)
        if creation is None:
            creation = str(self.game['creation'])
        return (value.get('pid') == self.game['pid'] and
                str(value.get('creation_filetime')) == creation and
                value.get('build_id') == self.build_id)

    def _exchange(self, line, kind):
        with self.lock:
            if self.closed or self.child is None or self.child.poll() is not None:
                raise NativeReadError('collector_not_running')
            if self.connection_failed:
                raise NativeReadError('collector_connection_failed')
            self.command_id += 1
            try:
                pipelined = getattr(self, '_pipelined', None)
                if pipelined is None:
                    self.child.stdin.write(line + '\n')
                    self.child.stdin.flush()
                elif not pipelined or pipelined.popleft() != line:
                    raise NativeReadError('collector_pipeline_command_mismatch')
                item = self._next()  # Logs the original pending kind, unchanged.
                payload = item['payload']
                if payload.get('command_id') != self.command_id:
                    raise NativeReadError('collector_response_out_of_order')
                if (item.get('kind') == 'native_packet_discarded'
                        and getattr(self, '_packet_fast_mode', False)
                        and self.packet_id is not None
                        and pipelined is None
                        and payload.get('reason') in (
                            'owner_anchor_mismatch', 'object_vtable_mismatch',
                            'unstable_double_read', 'packet_anchor_changed',
                            'read_failed_or_partial', 'packet_time_limit_exceeded',
                        )):
                    false_fields = ('pending', 'validated', 'product_eligible', 'atomic_snapshot', 'aba_excluded')
                    if (not self._identity_matches(payload) or type(payload.get('packet_id')) is not int
                            or payload['packet_id'] != self.packet_id
                            or payload.get('packet_invalidated') is not True
                            or payload.get('runtime_semantics') is not None
                            or any(payload.get(field) is not False for field in false_fields)):
                        raise NativeReadError('collector_discarded_fast_packet_mismatch')
                    packet, self.packet_id = self.packet_id, None
                    self._packet_fast_mode = False
                    raise PacketAnchorChanged(packet, payload['reason'])
                if item.get('kind') == 'native_packet_discarded' and line == f'end_retry {self.packet_id}':
                    mismatch = payload.get('anchor_mismatch')
                    false_fields = ('pending', 'validated', 'product_eligible', 'atomic_snapshot', 'aba_excluded')
                    if (self.packet_id is None or pipelined is not None or kind != 'native_packet_finished' or
                            not self._identity_matches(payload) or type(payload.get('packet_id')) is not int or
                            payload['packet_id'] != self.packet_id or type(payload.get('commands')) is not int or
                            payload['commands'] != self.pending_commands or
                            self.command_id != self.packet_id + self.pending_commands + 1 or
                            payload.get('reason') != 'packet_anchor_changed_at_end' or
                            payload.get('packet_invalidated') is not True or payload.get('runtime_semantics') is not None or
                            any(payload.get(field) is not False for field in false_fields) or
                            not isinstance(mismatch, dict) or mismatch.get('phase') != 'packet_end'):
                        raise NativeReadError('collector_discarded_packet_mismatch')
                    try:
                        slot, expected, observed = (number(mismatch[key])
                            for key in ('owner_slot', 'expected_owner', 'observed_owner'))
                    except (KeyError, ValueError) as error:
                        raise NativeReadError('collector_discarded_anchor_invalid') from error
                    if not (0 < slot < 2**64 and 0 < expected < 2**64 and 0 <= observed < 2**64
                            and expected != observed):
                        raise NativeReadError('collector_discarded_anchor_invalid')
                    packet, self.packet_id = self.packet_id, None
                    self._packet_fast_mode = False
                    raise PacketAnchorChanged(packet)
                if item.get('kind') == 'native_error':
                    raise NativeReadError(payload.get('reason', 'native_error'))
                if item.get('kind') != kind:
                    raise NativeReadError('collector_packet_record_kind_mismatch')
                return payload
            except PacketAnchorChanged:
                raise
            except Exception:
                self.connection_failed = True
                raise

    @contextmanager
    def _pipeline(self, lines):
        """Send bounded ordinary packet reads; consume each via its usual decoder."""
        with self.lock:
            if (self.packet_id is None or self._pipelined is not None or
                    not 1 <= len(lines) <= self.max_pipeline_reads or
                    self.pending_commands + len(lines) > self._packet_command_limit or
                    self.closed or self.connection_failed or self.child is None or
                    self.child.poll() is not None):
                raise NativeReadError('collector_pipeline_unavailable')
            # Count CRLF even if the local text pipe uses LF. Keep the write within
            # one native input chunk; unusually large groups use the serial path.
            if sum(len(line) + 2 for line in lines) > self.max_pipeline_bytes:
                yield False
                return
            self._pipelined = deque(lines)
            write_ok = False
            try:
                self.child.stdin.write('\n'.join(lines) + '\n')
                self.child.stdin.flush()
                write_ok = True
                yield True
                if self._pipelined:
                    raise NativeReadError('collector_pipeline_incomplete')
            except BaseException:
                # Only poison the connection when the wire can be out of sync
                # (write/flush failed or unread pipelined responses remain in flight).
                if not write_ok or self._pipelined:
                    self.connection_failed = True
                raise
            finally:
                self._pipelined = None

    def begin(self, max_commands, max_elapsed_ms, *, fast: bool = False):
        if (self.packet_id is not None or type(max_commands) is not int or
                type(max_elapsed_ms) is not int or not 1 <= max_commands <= 12000 or
                not 1 <= max_elapsed_ms <= 300000 or type(fast) is not bool):
            raise ValueError('packet_begin_invalid')
        use_fast = fast and self.supports_fast_packet
        verb = 'begin_fast' if use_fast else 'begin'
        expected_mapping = 'packet_rpm_anchors_fast_v1' if use_fast else 'packet_observed_pages_ranges_end_pending_v3'
        value = self._exchange(f'{verb} {max_commands} {max_elapsed_ms}', 'native_packet_started')
        if (not self._identity_matches(value) or value.get('packet_id') != self.command_id or value.get('pending') is not True or
                value.get('validated') is not False or value.get('max_commands') != max_commands or
                value.get('max_elapsed_ms') != max_elapsed_ms or
                value.get('mapping_validation') != expected_mapping):
            self.connection_failed = True
            raise NativeReadError('collector_packet_begin_mismatch')
        self.packet_id, self.pending_commands = self.command_id, 0
        self._packet_command_limit = max_commands
        self._packet_fast_mode = use_fast
        return value

    def _pending(self, payload):
        expected_mapping = (
            'packet_rpm_anchors_fast_v1'
            if getattr(self, '_packet_fast_mode', False)
            else 'packet_observed_pages_ranges_end_pending_v3'
        )
        if (not self._identity_matches(payload) or self.packet_id is None or payload.get('packet_id') != self.packet_id or
                payload.get('pending') is not True or payload.get('validated') is not False or
                payload.get('mapping_validation') != expected_mapping):
            self.connection_failed = True
            raise NativeReadError('collector_pending_identity_mismatch')
        self.pending_commands += 1

    def _read_line(self, address, size, owner_slot, expected_owner, span):
        values = (address, size, owner_slot, expected_owner, span)
        if (self.packet_id is None or any(type(value) is not int for value in values) or
                min(address, owner_slot, expected_owner) <= 0 or
                not 1 <= size <= self.effective_max_read_size or
                not 1 <= span <= self.effective_max_owner_span or
                address < expected_owner or address + size > expected_owner + span or
                max(address + size, owner_slot + 8, expected_owner + span) >= 2**64):
            raise ValueError('watch_read_invalid')
        return 'read ' + ' '.join(map(str, values))

    def read(self, address, size, owner_slot, expected_owner, span):
        p = self._exchange(self._read_line(address, size, owner_slot, expected_owner, span),
                           'native_pending_sample')
        try:
            self._pending(p)
            if (number(p['address']) != address or p.get('size') != size or
                    number(p['owner_address']) != owner_slot or
                    number(p['expected_owner']) != expected_owner or
                    p.get('double_read_equal') is not True or p.get('owner_anchor_checked') is not True):
                raise ValueError('sample_shape')
            raw = bytes.fromhex(p['bytes_hex'])
            if len(raw) != size:
                raise ValueError('sample_size')
            return raw
        except Exception as error:
            self.connection_failed = True
            raise NativeReadError('collector_pending_sample_mismatch') from error

    def _read_batch_token(self, address, size, owner_slot, expected_owner, span):
        values = (address, size, owner_slot, expected_owner, span)
        if (self.packet_id is None or any(type(value) is not int for value in values) or
                min(address, owner_slot, expected_owner) <= 0 or
                not 1 <= size <= self.effective_max_read_size or
                not 1 <= span <= self.effective_max_owner_span or
                address < expected_owner or address + size > expected_owner + span or
                max(address + size, owner_slot + 8, expected_owner + span) >= 2**64):
            raise ValueError('watch_read_invalid')
        return f'{address:#x}:{size}:{owner_slot:#x}:{expected_owner:#x}:{span:#x}'

    def read_batch(self, requests):
        """Read 1..64 bounded owned ranges in a single packet command."""
        if not requests or len(requests) > self.max_read_batch_items:
            raise ValueError('watch_read_batch_size_invalid')
        tokens = []
        total_bytes = 0
        for req in requests:
            if type(req) is not tuple or len(req) != 5:
                raise ValueError('watch_read_invalid')
            tokens.append(self._read_batch_token(*req))
            total_bytes += req[1]
        if total_bytes > self.effective_max_batch_bytes:
            raise ValueError('watch_read_batch_bytes_invalid')
        line = 'read_batch ' + ' '.join(tokens)
        if len(line) > self.max_read_batch_line_chars:
            raise ValueError('watch_read_batch_line_too_long')
        p = self._exchange(line, 'native_pending_batch_sample')
        try:
            self._pending(p)
            items = p.get('items')
            if (p.get('count') != len(requests) or type(items) is not list or len(items) != len(requests)
                    or p.get('double_read_equal') is not True or p.get('owner_anchor_checked') is not True
                    or p.get('object_lifetime') != 'unproven' or p.get('runtime_semantics') is not None
                    or p.get('atomic_snapshot') is not False):
                raise ValueError('batch_sample_shape')
            out = []
            for req, hex_str in zip(requests, items):
                if type(hex_str) is not str:
                    raise ValueError('batch_sample_item_type')
                raw = bytes.fromhex(hex_str)
                if len(raw) != req[1]:
                    raise ValueError('batch_sample_item_size')
                out.append(raw)
            return tuple(out)
        except Exception as error:
            self.connection_failed = True
            raise NativeReadError('collector_pending_batch_sample_mismatch') from error

    def _object_line(self, address, vtable_rva, fields):
        if (self.packet_id is None or not 0 < address < 2**64 or not 0 <= vtable_rva < 2**64 or
                not 1 <= len(fields) <= 64 or len(set(fields)) != len(fields) or
                sum(size for _, size in fields) > 4096 or any(
                    not 0 <= offset <= 1048576 or not 1 <= size <= 4096 or
                    offset + size > 1048576 or address + offset + size >= 2**64
                    for offset, size in fields)):
            raise ValueError('watch_object_invalid')
        return f'object {address} {vtable_rva} ' + ' '.join(f'{offset}:{size}' for offset, size in fields)

    def object_fields(self, address, vtable_rva, fields):
        fields = tuple((number(offset), number(size)) for offset, size in fields)
        p = self._exchange(self._object_line(address, vtable_rva, fields), 'native_pending_object_snapshot')
        try:
            self._pending(p)
            if (number(p['object_address']) != address or number(p['vtable_rva']) != vtable_rva or
                    p.get('vtable_checked_per_field') is not True or p.get('atomic_snapshot') is not False or
                    p.get('owner_proven') is not False or p.get('runtime_semantics') is not None or
                    len(p.get('fields', [])) != len(fields)):
                raise ValueError('object_shape')
            result = {}
            for key, field in zip(fields, p['fields']):
                if ((number(field['offset']), field['size']) != key or field.get('error') is not None or
                        field.get('stable') is not True):
                    raise ValueError('object_field_unstable')
                first, second = bytes.fromhex(field['first_hex']), bytes.fromhex(field['second_hex'])
                if first != second or len(first) != key[1]:
                    raise ValueError('object_field_bytes')
                result[key] = first
            return result
        except Exception as error:
            self.connection_failed = True
            raise NativeReadError('collector_pending_object_mismatch') from error

    @property
    def supports_vtable_scan_resume(self) -> bool:
        greeting = self._greeting()
        return self.supports_vtable_scan and greeting.get('vtable_scan_resume') is True

    def scan_vtable(self, vtable_rva: int, *, max_hits: int = 8, max_ms: int = 3000) -> tuple[int, ...]:
        """Scan committed private RW memory for objects whose leading QWORD equals base + vtable_rva."""
        return self._scan_vtable(vtable_rva, max_hits, max_ms)[0]

    def scan_vtable_slice(self, vtable_rva: int, *, start: int, max_hits: int, max_ms: int) -> tuple[tuple[int, ...], int]:
        """Search on from ``start`` (0 is the beginning).

        Returns the hits and where the next slice begins, which is 0 once the end was reached.
        """
        if not self.supports_vtable_scan_resume or type(start) is not int or not 0 <= start < 2**64 or start & 7:
            raise ValueError('scan_vtable_invalid')
        return self._scan_vtable(vtable_rva, max_hits, max_ms, start)

    def _scan_vtable(self, vtable_rva: int, max_hits: int, max_ms: int, start: int | None = None) -> tuple[tuple[int, ...], int]:
        if self.packet_id is not None:
            raise ValueError('scan_vtable_forbidden_in_packet')
        if (type(vtable_rva) is not int or not 0 <= vtable_rva < 2**64
                or type(max_hits) is not int or not 1 <= max_hits <= 64
                or type(max_ms) is not int or not 1 <= max_ms <= 15000):
            raise ValueError('scan_vtable_invalid')
        line = f'scan_vtable {vtable_rva:#x} {max_hits} {max_ms}'
        p = self._exchange(line if start is None else f'{line} {start:#x}', 'native_vtable_scan')
        try:
            hits_raw = p.get('hits')
            if (not self._identity_matches(p)
                    or number(p['vtable_rva']) != vtable_rva
                    or p.get('runtime_semantics') is not None
                    or type(hits_raw) is not list
                    or p.get('hit_count') != len(hits_raw)):
                raise ValueError('vtable_scan_shape')
            hits = []
            for raw in hits_raw:
                addr = number(raw)
                if not 0 < addr < 2**64:
                    raise ValueError('vtable_scan_hit_invalid')
                hits.append(addr)
            following = 0 if start is None else number(p['next_address'])
            if following and following < start:  # the same place means a slice without time to read
                raise ValueError('vtable_scan_next_address_invalid')
            return tuple(hits), following
        except Exception as error:
            self.connection_failed = True
            raise NativeReadError('collector_vtable_scan_mismatch') from error

    def end(self):
        return self._end('end')

    def end_retry(self):
        greeting = self._greeting()
        return self._end('end_retry' if greeting and greeting.get('packet_end_retry') is True else 'end')

    def discard(self, packet_id=None):
        """Abort the active packet without anchor/mapping validation when supported."""
        if packet_id is not None:
            if type(packet_id) is not int or packet_id <= 0:
                raise ValueError('packet_id_invalid')
            if self.packet_id is None:
                raise ValueError('packet_not_started')
            if packet_id != self.packet_id:
                raise ValueError('packet_id_mismatch')
        elif self.packet_id is None:
            return None
        if self.supports_packet_discard:
            packet, commands = self.packet_id, self.pending_commands
            p = self._exchange(f'discard {packet}', 'native_packet_discarded')
            false_fields = ('pending', 'validated', 'product_eligible', 'atomic_snapshot', 'aba_excluded')
            if (not self._identity_matches(p) or type(p.get('packet_id')) is not int or
                    p['packet_id'] != packet or type(p.get('commands')) is not int or
                    p['commands'] != commands or
                    self.command_id != packet + commands + 1 or
                    p.get('reason') != 'packet_discarded_by_client' or
                    p.get('packet_invalidated') is not True or p.get('runtime_semantics') is not None or
                    any(p.get(field) is not False for field in false_fields)):
                self.connection_failed = True
                raise NativeReadError('collector_packet_discard_mismatch')
            self.packet_id = None
            self._packet_fast_mode = False
            return p
        try:
            return self.end_retry()
        except PacketAnchorChanged as error:
            return {'packet_id': error.packet_id, 'packet_invalidated': True,
                    'validated': False, 'pending': False}

    def _end(self, verb):
        if self.packet_id is None:
            raise ValueError('packet_not_started')
        packet, commands = self.packet_id, self.pending_commands
        expected_mapping = (
            'packet_rpm_anchors_fast_v1'
            if getattr(self, '_packet_fast_mode', False)
            else 'packet_observed_pages_initial_ranges_and_end_v3'
        )
        p = self._exchange(f'{verb} {packet}', 'native_packet_finished')
        if (not self._identity_matches(p) or p.get('packet_id') != packet or p.get('validated') is not True or
                p.get('pending') is not False or p.get('commands') != commands or
                p.get('first_command_id') != (packet + 1 if commands else 0) or
                p.get('last_command_id') != (self.command_id - 1 if commands else 0) or
                p.get('mapping_validation') != expected_mapping or
                p.get('anchor_validation') != 'per_request_and_end' or
                p.get('identity_and_file_verified_at_end') is not True or
                p.get('atomic_snapshot') is not False or p.get('aba_excluded') is not False):
            self.connection_failed = True
            raise NativeReadError('collector_packet_end_mismatch')
        self.packet_id = None
        self._packet_fast_mode = False
        return p


class WatchReads(PacketReads):
    """Deduplicate first-pass requests; always issue every final comparison."""

    def read(self, *key):
        if self.phase == 'discovery' and key in self.saved:
            return self.saved[key]
        return super().read(*key)


def parse_time(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('source_timestamp_has_no_timezone')
    return result.astimezone(timezone.utc)


class _SourceBlocks(dict):
    """Index small overlapping samples without scanning the whole artifact."""

    def __init__(self):
        super().__init__()
        self.pages = {}

    def remember(self, key, raw):
        start, length = key
        end = start + length
        pages = range(start // 4096, (end - 1) // 4096 + 1)
        candidates = set()
        for page in pages:
            candidates.update(self.pages.get(page, ()))
        for old_start, old_length in candidates:
            left, right = max(start, old_start), min(end, old_start + old_length)
            if left < right and raw[left - start:right - start] != self[(old_start, old_length)][left - old_start:right - old_start]:
                raise ValueError('source_native_changed')
        self[key] = raw
        for page in pages:
            self.pages.setdefault(page, set()).add(key)


class SavedReads:
    """Closed artifact bytes used only to compile a request plan."""

    def __init__(self, records, game, build):
        self.blocks = _SourceBlocks()
        self.module_blocks = _SourceBlocks()
        self.module_base, self.module_size = None, None
        module_capable = False
        identity, packet, last_command = False, None, 0

        def same_identity(p):
            return (p.get('pid') == game['pid'] and str(p.get('creation_filetime')) == str(game['creation']) and
                    p.get('build_id') == build)

        def remember(blocks, key, raw):
            blocks.remember(key, raw)

        def sample(p, blocks):
            if (not identity or not same_identity(p) or p.get('double_read_equal') is not True or
                    p.get('owner_anchor_checked') is not True):
                raise ValueError('source_native_sample_unverified')
            raw, address = bytes.fromhex(p['bytes_hex']), number(p['address'])
            slot, owner = number(p['owner_address']), number(p['expected_owner'])
            if (type(p.get('size')) is not int or not 1 <= p['size'] <= 4096 or len(raw) != p['size'] or
                    min(slot, owner, address) <= 0 or max(slot + 8, address + len(raw)) >= 2**64):
                raise ValueError('source_native_size_or_owner_invalid')
            remember(blocks, (address, len(raw)), raw)

        def object_snapshot(p, blocks):
            if (not identity or not same_identity(p) or p.get('vtable_checked_per_field') is not True or
                    p.get('owner_proven') is not False or p.get('atomic_snapshot') is not False or
                    p.get('runtime_semantics') is not None or number(p.get('object_address', 0)) <= 0 or
                    number(p.get('vtable_rva', -1)) < 0 or not 1 <= len(p.get('fields', [])) <= 64):
                raise ValueError('source_object_snapshot_unverified')
            fields, total = set(), 0
            for field in p['fields']:
                offset, size = number(field['offset']), field['size']
                if (type(size) is not int or not 1 <= size <= 4096 or not 0 <= offset <= 1048576 or
                        offset + size > 1048576 or (offset, size) in fields or field.get('error') is not None or
                        field.get('stable') is not True or field.get('first_hex') != field.get('second_hex') or
                        len(bytes.fromhex(field['first_hex'])) != size):
                    raise ValueError('source_object_field_unverified')
                fields.add((offset, size))
                total += size
                address = number(p['object_address']) + offset
                if address + size >= 2**64:
                    raise ValueError('source_object_field_address_invalid')
                remember(blocks, (address, size), bytes.fromhex(field['first_hex']))
            if total > 4096:
                raise ValueError('source_object_field_budget_invalid')

        def module_sample(p, blocks, module_blocks):
            rva, size = number(p.get('rva', -1)), p.get('size')
            if (not module_capable or type(self.module_base) is not int or
                    self.module_base <= 0 or self.module_base % 65536 or
                    type(self.module_size) is not int or not 4096 <= self.module_size <= 1 << 30 or
                    self.module_base + self.module_size >= 1 << 47 or
                    number(p.get('module_base', 0)) != self.module_base or
                    p.get('module_size') != self.module_size or
                    type(size) is not int or not 1 <= size <= 4096 or
                    type(rva) is not int or not 0 <= rva < self.module_size or
                    size > self.module_size - rva or
                    number(p.get('address', 0)) != self.module_base + rva or
                    p.get('double_read_equal') is not True or
                    p.get('main_image_mapping_verified') is not True or
                    p.get('owner_anchor_checked') is not False or
                    p.get('product_eligible') is not False or p.get('aba_excluded') is not False or
                    p.get('object_lifetime') != 'unproven' or p.get('runtime_semantics') is not None or
                    'owner_address' in p or 'expected_owner' in p):
                raise ValueError('source_module_sample_unverified')
            raw = bytes.fromhex(p['bytes_hex'])
            if len(raw) != size:
                raise ValueError('source_module_sample_size_invalid')
            key = (self.module_base + rva, size)
            remember(blocks, key, raw)
            remember(module_blocks, key, raw)

        for record in records:
            if record.get('schema') != 1 or record.get('source') != 'native':
                raise ValueError('source_native_envelope_invalid')
            p, kind = record['payload'], record['kind']
            if kind == 'native_identity':
                if (identity or packet is not None or p.get('pid') != game['pid'] or str(p.get('creation_filetime')) != str(game['creation']) or
                        p.get('image_sha256') != build):
                    raise ValueError('source_native_identity_mismatch')
                identity = True
                if p.get('identity_scope') == 'disk_file_and_remote_pe_headers':
                    self.module_base = number(p.get('module_base', 0))
                    self.module_size = p.get('module_size')
                continue
            command = p.get('command_id')
            if command is not None:
                if type(command) is not int or command != last_command + 1:
                    raise ValueError('source_command_sequence_invalid')
                last_command = command
            if kind == 'native_packet_started':
                # Historical bytes are usable only for a new research plan.
                # Preserve each recorded contract; never relabel older versions
                # or accept mixed markers. The live adapter above requires v3.
                end_markers = {
                    'packet_end_pending': 'packet_first_use_and_end',
                    'packet_observed_pages_end_pending_v2': 'packet_observed_pages_first_use_and_end_v2',
                    'packet_observed_pages_ranges_end_pending_v3': 'packet_observed_pages_initial_ranges_and_end_v3',
                }
                pending_marker = p.get('mapping_validation')
                if (not identity or packet is not None or not same_identity(p) or command is None or
                        p.get('packet_id') != command or p.get('pending') is not True or p.get('validated') is not False or
                        pending_marker not in end_markers or p.get('atomic_snapshot') is not False or
                        type(p.get('max_commands')) is not int or not 1 <= p['max_commands'] <= 12000 or
                        type(p.get('max_elapsed_ms')) is not int or not 1 <= p['max_elapsed_ms'] <= 300000):
                    raise ValueError('source_packet_begin_unverified')
                packet = {'id': command, 'blocks': _SourceBlocks(), 'module_blocks': _SourceBlocks(),
                          'commands': 0, 'maximum': p['max_commands'],
                          'pending_marker': pending_marker, 'end_marker': end_markers[pending_marker]}
            elif kind in ('native_pending_sample', 'native_pending_object_snapshot', 'native_pending_module_sample'):
                if (packet is None or command is None or not same_identity(p) or p.get('packet_id') != packet['id'] or
                        p.get('pending') is not True or p.get('validated') is not False or
                        p.get('mapping_validation') != packet['pending_marker'] or p.get('atomic_snapshot') is not False):
                    raise ValueError('source_pending_record_unverified')
                packet['commands'] += 1
                if packet['commands'] > packet['maximum']:
                    raise ValueError('source_packet_command_budget_exceeded')
                if kind == 'native_pending_sample':
                    sample(p, packet['blocks'])
                elif kind == 'native_pending_module_sample':
                    module_sample(p, packet['blocks'], packet['module_blocks'])
                else:
                    object_snapshot(p, packet['blocks'])
            elif kind == 'native_packet_finished':
                if (packet is None or command is None or not same_identity(p) or p.get('packet_id') != packet['id'] or
                        p.get('validated') is not True or p.get('pending') is not False or
                        p.get('commands') != packet['commands'] or
                        p.get('first_command_id') != (packet['id'] + 1 if packet['commands'] else 0) or
                        p.get('last_command_id') != (command - 1 if packet['commands'] else 0) or
                        command != packet['id'] + packet['commands'] + 1 or
                        p.get('mapping_validation') != packet['end_marker'] or
                        p.get('anchor_validation') != 'per_request_and_end' or
                        p.get('identity_and_file_verified_at_end') is not True or
                        p.get('atomic_snapshot') is not False or p.get('aba_excluded') is not False):
                    raise ValueError('source_packet_end_unverified')
                for key, value in packet['blocks'].items():
                    remember(self.blocks, key, value)
                for key, value in packet['module_blocks'].items():
                    remember(self.module_blocks, key, value)
                packet = None
            elif kind == 'native_sample':
                if packet is not None:
                    raise ValueError('source_normal_sample_inside_pending_packet')
                sample(p, self.blocks)
            elif kind == 'native_object_snapshot':
                if packet is not None:
                    raise ValueError('source_normal_object_inside_pending_packet')
                object_snapshot(p, self.blocks)
            elif kind == 'native_error':
                raise ValueError('source_packet_failed')
            elif kind == 'native_server_stopped':
                if packet is not None or command is not None:
                    raise ValueError('source_packet_unfinished')
            elif kind == 'native_server_ready':
                if not identity or packet is not None or command is not None:
                    raise ValueError('source_server_greeting_order_invalid')
                module_capable = p.get('module_packet_reads') is True
            elif command is not None or kind not in ('native_server_ready', 'native_metrics'):
                raise ValueError('source_unexpected_record')
        if not identity:
            raise ValueError('source_identity_missing')
        if packet is not None:
            raise ValueError('source_packet_unfinished')

    def get(self, address, size):
        return self._get(self.blocks, address, size)

    def module_read(self, rva, size):
        if (type(rva) is not int or type(size) is not int or self.module_size is None or
                self.module_base is None or not 0 <= rva < self.module_size or
                not 1 <= size <= 4096 or size > self.module_size - rva):
            raise ValueError('source_module_request_invalid')
        return self._get(self.module_blocks, self.module_base + rva, size)

    @staticmethod
    def _get(blocks, address, size):
        exact = blocks.get((address, size))
        if exact is not None:
            return exact
        candidates = [raw[address - start:address - start + size]
                      for (start, length), raw in blocks.items()
                      if start <= address and address + size <= start + length]
        if not candidates or any(raw != candidates[0] for raw in candidates):
            raise ValueError(f'source_required_bytes_missing_or_conflicting:{hex(address)}:{size}')
        return candidates[0]


def catalogs_in(value):
    if isinstance(value, dict):
        if isinstance(value.get('containers'), list) and value['containers'] and 'slots' in value['containers'][0]:
            yield value
        else:
            for child in value.values():
                yield from catalogs_in(child)
    elif isinstance(value, list):
        for child in value:
            yield from catalogs_in(child)


@dataclass
class WatchPlan:
    source: dict
    saved: SavedReads
    focus: dict
    catalogs: list
    game: dict
    session_id: str
    launch_token: str
    max_age: float
    provenance: dict

    def __post_init__(self):
        if (self.source.get('build_id') != BUILD_ID or self.source.get('packet_consistent') is not True or
                self.source.get('product_eligible') is not False or len(self.source.get('controls', [])) != 6 or
                self.focus.get('complete') is not True or self.focus.get('build_id') != BUILD_ID or
                self.focus.get('product_eligible') is not False or
                self.focus.get('session_id') != self.session_id or
                identity_key(self.focus.get('game')) != identity_key(self.game) or
                self.source['provenance']['session_id'] != self.session_id or
                identity_key(self.source['provenance']['game']) != identity_key(self.game)):
            raise ValueError('plan_source_not_complete_same_session_six_row_menu')
        if not math.isfinite(self.max_age) or not 1 <= self.max_age <= 3600:
            raise ValueError('plan_age_limit_invalid')
        self.finished = min(parse_time(self.source['finished_at']), parse_time(self.focus['finished_at']))
        self.monotonic_origin = time.monotonic()
        self.age_at_origin = (datetime.now(timezone.utc) - self.finished).total_seconds()
        self.nodes, self.rows, self.headers = {}, {}, {}
        self.all_catalogs = list(catalogs_in(self.source)) + self.catalogs
        paths = [row['ancestor_path'] for row in self.source['controls']]
        paths += self.source.get('negative_controls', [])
        for path in paths:
            if not 1 <= len(path) <= 32 or number(path[0]['display']) != number(self.source['chain']['root']):
                raise ValueError('plan_display_path_invalid')
            parent, seen = number(self.source['chain']['stage']), set()
            for item in path:
                address, slot, vt = number(item['display']), number(item['owner_slot']), number(item['vtable_rva'])
                node = {**item, 'address': address, 'slot': slot, 'parent': parent, 'vt': vt}
                if (min(address, slot) <= 0 or address in seen or vt not in (VT['container'], VT['text']) or
                        address in self.nodes and self.nodes[address] != node):
                    raise ValueError('plan_node_conflicting_or_unknown')
                self.nodes[address] = node
                seen.add(address)
                parent = address
        root_node = self.nodes[number(self.source['chain']['root'])]
        if root_node['slot'] != number(self.source['chain']['root_owner_slot']):
            raise ValueError('plan_root_owner_slot_mismatch')
        for row in self.source['controls']:
            address, s = number(row['display']), number(row['as3'])
            if address not in self.nodes or s in self.rows or not any(
                    number(n['display']) == address for n in row['ancestor_path']):
                raise ValueError('plan_control_identity_invalid')
            self.rows[s] = row
        for node in self.nodes.values():
            if node['parent'] in self.nodes:
                parent = node['parent']
                if self.nodes[parent]['vt'] != VT['container']:
                    raise ValueError('plan_parent_not_container')
                array, count = struct.unpack('<2Q', self.saved.get(parent + 0xd8, 16))
                if (not 0 < count <= 256 or not array or not array <= node['slot'] < array + count * 16 or
                        (node['slot'] - array) % 16):
                    raise ValueError('plan_child_membership_invalid')
                self.headers[parent] = array, count
        focus_nodes = self.focus.get('nodes', [])
        if not 2 <= len(focus_nodes) <= 16 or number(focus_nodes[0]['display']) != number(self.source['navigation'][-1]['display']):
            raise ValueError('plan_navigation_focus_scope_missing')
        self.scope_nodes = {}
        for item in focus_nodes[:-1]:
            if number(item['display']) not in self.nodes or number(item['as3']) in self.scope_nodes:
                raise ValueError('plan_focus_scope_not_in_display_path')
            self.scope_nodes[number(item['as3'])] = item
        self.check_age()

    def check_age(self):
        age = max((datetime.now(timezone.utc) - self.finished).total_seconds(),
                  self.age_at_origin + time.monotonic() - self.monotonic_origin)
        if age < -5 or age > self.max_age:
            raise ValueError('plan_expired_or_future')
        return age

    def catalog(self, traits):
        found = []
        for catalog in self.all_catalogs:
            for index, container in enumerate(catalog['containers']):
                if number(container['address']) == traits + 0x28:
                    found.append(catalog['containers'][index:])
        if not found or any(value != found[0] for value in found[1:]) or not 1 <= len(found[0]) <= 16:
            raise ValueError('plan_traits_catalog_missing_or_conflicting')
        return found[0]


class NarrowMenu:
    def __init__(self, plan, io, base):
        self.plan, self.io, self.base = plan, io, base
        self.menu = MenuPacket(io, base, HINT_NAMES)
        self.checked_nodes, self.bridges, self.traits, self.bindings = {}, {}, set(), {}

    def node(self, address):
        if address in self.checked_nodes:
            return self.checked_nodes[address]
        expected = self.plan.nodes[address]
        slot, parent = expected['slot'], expected['parent']
        if parent in self.plan.nodes:
            self.node(parent)
            p = self.plan.nodes[parent]
            raw = self.io.read(parent + 0xd8, 16, p['slot'], parent, 0xe8)
            array, count = struct.unpack('<2Q', raw)
            if (array, count) != self.plan.headers[parent]:
                raise ValueError('current_child_array_or_count_changed')
            if u64(self.io.read(slot, 8, parent + 0xd8, array, count * 16)) != address:
                raise ValueError('current_child_membership_changed')
        if u64(self.io.read(address, 8, slot, address, 0xe8)) != self.base + expected['vt']:
            raise ValueError('current_display_type_changed')
        if u64(self.io.read(address + 0x38, 8, slot, address, 0xe8)) != parent:
            raise ValueError('current_display_parent_changed')
        flags = self.io.read(address + 0x6a, 4, slot, address, 0xe8)
        visible = bool(int.from_bytes(flags[:2], 'little') & 0x4000)
        current = {**expected, 'own_visible': visible, 'bridge_index': flags[3],
                   'owner_slot': slot, 'kind': 'container' if expected['vt'] == VT['container'] else 'text'}
        self.checked_nodes[address] = current
        # Recheck meaningful path names; do not reinterpret instanceNN as roles.
        if expected['name'] in HINT_NAMES:
            extra = u64(self.io.read(address + 0x70, 8, slot, address, 0xe8))
            if not extra:
                raise ValueError('current_named_path_extra_missing')
            name_node = u64(self.io.read(extra + 0x10, 8, address + 0x70, extra, 0x18))
            if self.menu.string(name_node, extra + 0x10) != expected['name']:
                raise ValueError('current_named_path_changed')
        return current

    def bridge(self, item):
        address, expected_s, expected_t = number(item['display']), number(item['as3']), number(item['traits'])
        if expected_s in self.bridges:
            return self.bridges[expected_s]
        node = self.node(address)
        index = node['bridge_index']
        if not index or node['vt'] != VT['container']:
            raise ValueError('current_bridge_type_unknown')
        interface = address + index * 4
        raw = self.io.read(interface, 32, node['slot'], address, 0x500)
        weak, strong = u64(raw, 8), u64(raw, 16)
        s, slot = strong or weak, interface + (16 if strong else 8)
        if (u64(raw) != self.base + VT['movieclip_bridge'] or u64(raw, 24) != address or
                s != expected_s or not s or s & 7):
            raise ValueError('current_bridge_or_instance_changed')
        if u64(self.io.read(s, 8, slot, s, 0x90)) - self.base not in (0x04ec3fe0, 0x04ec3e78):
            raise ValueError('current_as3_type_unknown')
        if u64(self.io.read(s + 0x88, 8, slot, s, 0x90)) != address:
            raise ValueError('current_as3_display_backlink_changed')
        if u64(self.io.read(s + 0x28, 8, slot, s, 0x90)) != expected_t:
            raise ValueError('current_traits_changed')
        result = s, slot, expected_t
        self.bridges[s] = result
        return result

    def binding(self, traits, s, name, kind):
        key = traits, name, kind
        if key in self.bindings:
            return self.bindings[key]
        if u64(self.io.read(traits, 8, s + 0x28, traits, 0x48)) != self.base + 0x04eaa590:
            raise ValueError('current_traits_type_unknown')
        groups = self.plan.catalog(traits)
        found = [(i, group, row) for i, group in enumerate(groups) for row in group['slots'] if row.get('name') == name]
        if len(found) != 1:
            raise ValueError('current_field_binding_ambiguous_or_missing')
        index, group, row = found[0]
        anchor, owner, span, child_base = s + 0x28, traits, 0x48, None
        for g in groups[:index + 1]:
            address = number(g['address'])
            base, parent, array, count = (g['base_index'], number(g['parent_container']),
                                         number(g['slot_array']), g['own_count'])
            if (type(base) is not int or type(count) is not int or not 0 <= base <= 1024 or
                    not 0 <= count <= 1024 or count and not array or
                    child_base is not None and base + count != child_base):
                raise ValueError('plan_traits_shape_invalid')
            expected = struct.pack('<4Q', base, parent, array, count)
            if self.io.read(address, 32, anchor, owner, span) != expected:
                raise ValueError('current_traits_container_changed')
            anchor, owner, span, child_base = address + 8, parent, 32, base
        row_address, array = number(row['row_address']), number(group['slot_array'])
        count = group['own_count']
        if not array <= row_address < array + count * 64 or (row_address - array) % 64:
            raise ValueError('plan_row_not_in_current_container')
        raw = self.io.read(row_address, 64, number(group['address']) + 16, array, count * 64)
        decoded = decode_slot_rows(raw, 0)[0]
        if (raw.hex() != row['raw_hex'] or decoded['storage'] != kind or
                not 0x90 <= decoded['offset_or_index'] <= 65528):
            raise ValueError('current_field_binding_row_or_type_changed')
        if self.menu.string(decoded['name_node'], row_address) != name:
            raise ValueError('current_field_binding_name_changed')
        self.bindings[key] = decoded['offset_or_index']
        return self.bindings[key]

    def field(self, item, name, kind='boolean'):
        s, slot, traits = self.bridge(item)
        offset = self.binding(traits, s, name, kind)
        size = 1 if kind == 'boolean' else 8
        raw = self.io.read(s + offset, size, slot, s, offset + size)
        value = int.from_bytes(raw, 'little')
        if kind == 'boolean':
            if value not in (0, 1):
                raise ValueError('current_noncanonical_boolean')
            return bool(value)
        return value

    def scope_leaf(self):
        current = number(self.plan.focus['nodes'][0]['as3'])
        seen, result = set(), []
        while current in self.plan.scope_nodes:
            if current in seen:
                raise ValueError('current_focus_chain_cycle')
            seen.add(current)
            item = self.plan.scope_nodes[current]
            focused = self.field(item, '_isFocused')
            child_focus = self.field(item, '_isChildFocused')
            child = self.field(item, '_mostRecentlyFocusedChild', 'reference_wrapper')
            result.append({'as3': hex(current), '_isFocused': focused,
                           '_isChildFocused': child_focus, '_mostRecentlyFocusedChild': hex(child)})
            if focused or not child_focus:
                raise ValueError('home_navigation_child_focus_not_current')
            if not child or child & 3:
                raise ValueError('current_focus_reference_null_or_tagged')
            current = child
        if current not in self.plan.rows:
            raise ValueError('current_focus_leaf_outside_planned_home_rows')
        return current, result

    def collect(self):
        chain = self.menu.chain(number(self.plan.source['chain']['activity']))
        if chain != self.plan.source['chain'] or chain['activation_latch_candidate'] is not True:
            raise ValueError('current_activity_owner_chain_changed_or_inactive')
        leaf, scope = self.scope_leaf()  # Reject cached Home focus on Help early.
        focused, controls = [], []
        for s, item in self.plan.rows.items():
            value = self.field(item, '_isFocused')
            controls.append({'display': item['display'], 'as3': hex(s), '_isFocused': value})
            if value:
                focused.append(s)
        if focused != [leaf]:
            raise ValueError('current_focus_leaf_and_six_rows_disagree')
        row = self.plan.rows[leaf]
        current_path = [self.node(number(n['display'])) for n in row['ancestor_path']]
        if not all(n['own_visible'] for n in current_path):
            raise ValueError('current_focused_path_hidden')
        # Negative controls are observed; their visibility cannot certify modal order.
        negative = []
        for path in self.plan.source.get('negative_controls', []):
            if path[-1].get('name') != 'popupContainer':
                continue
            nodes = [self.node(number(n['display'])) for n in path]
            # The live MainMenu retains a visible container with two children
            # while no confirmation is displayed. Its name/visible bit is not a
            # modal predicate. Preserve the observation without certifying global
            # focus; product, modal_order and controls_usable remain false.
            negative.append({'display': nodes[-1]['display'],
                             'visible_within_root': all(n['own_visible'] for n in nodes),
                             'modal_presence': None,
                             'reason': 'container_visibility_does_not_identify_an_active_modal'})
        label_node = self.node(number(row['label_display']))
        if label_node['vt'] != VT['text'] or label_node['name'] != 'labelField':
            raise ValueError('current_label_type_or_path_unknown')
        label = self.menu.text(label_node)
        if not label or '\0' in label:
            raise ValueError('current_label_empty_or_embedded_nul')
        return {'chain': chain, 'focus_scope': scope, 'controls': controls,
                'negative_controls': negative,
                'focused_candidate': {'display': row['display'], 'as3': hex(leaf),
                    'label_display': row['label_display'], 'label': label,
                    'visible_within_root': True, 'visible_in_game': None,
                    'activation_available': None, 'ancestor_path': [
                        {'display': n['display'], 'owner_slot': hex(n['slot']), 'name': n['name'],
                         'own_visible': n['own_visible']} for n in current_path]}}


def watch_once(session, plan, *, limits=Limits(max_requests=1800, max_seconds=15), emit=lambda item: None):
    limits.validate()
    result = {'schema': 1, 'kind': 'current_menu_watch_packet', 'source': 'native_research',
        'build_id': BUILD_ID, 'capture_epoch': uuid.uuid4().hex, 'started_at': utc(),
        'product_eligible': False, 'runtime_semantics': None, 'packet_consistent': False,
        'controls_usable': False, 'focused_candidate': None, 'atomic_snapshot': False,
        'generation': None, 'object_lifetime': 'unproven', 'aba_excluded': False,
        'active_view_verified': False, 'modal_order_verified': False, 'frame_verified': False,
        'unknown_reasons': ['stage_and_modal_order_unproven', 'frame_and_object_lifetime_unproven',
                            'read_plan_scope_is_home_navigation_not_global_current_view']}
    io = WatchReads(session, limits, emit)
    try:
        result['source_age_seconds'] = plan.check_age()
        if identity_key(session.game) != identity_key(plan.game) or session.build_id != BUILD_ID:
            raise ValueError('current_process_or_build_differs_from_plan')
        if session.module_base != number(plan.source['module_base']):
            raise ValueError('current_module_base_changed')
        result['packet_start'] = session.begin(limits.max_requests, math.ceil(limits.max_seconds * 1000))
        menu = NarrowMenu(plan, io, session.module_base)
        candidate = menu.collect()
        io.recheck()
        io.phase = 'final_owner_chain'
        if menu.menu.chain(number(plan.source['chain']['activity'])) != candidate['chain']:
            raise ValueError('owner_chain_changed_at_packet_end')
        result['packet_end'] = session.end()
        if time.monotonic() - io.started > limits.max_seconds:
            raise ValueError('time_budget_exceeded_after_packet_end')
        plan.check_age()
        result.update(candidate)
        result['packet_consistent'] = True
    except Exception as error:
        result.update({'focused_candidate': None, 'packet_consistent': False,
                       'error': {'type': type(error).__name__, 'message': str(error)}})
    result.update({'request_count': io.count, 'unique_read_count': len(io.saved),
                   'elapsed_seconds': time.monotonic() - io.started, 'finished_at': utc()})
    return result


def load_plan(source_path, focus_path, catalog_paths, state, *, max_age):
    session = Path(state['session_directory']).resolve(strict=True)
    provenance = {'scope': 'old_artifacts_are_read_plans_only', 'artifacts': []}
    def read_json(path):
        path = Path(path).resolve(strict=True)
        if not path.is_relative_to(session) or path.stat().st_size > 16 * 1024 * 1024:
            raise ValueError('plan_artifact_outside_session_or_too_large')
        raw = path.read_bytes()
        provenance['artifacts'].append({'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()})
        return json.loads(raw.decode('utf-8-sig'))
    source, focus = read_json(source_path), read_json(focus_path)
    all_catalogs = []
    for path in catalog_paths:
        value = read_json(path)
        if (value.get('build_id') != BUILD_ID or value.get('complete') is not True or
                identity_key(value.get('game')) != identity_key(state['game'])):
            raise ValueError('supplemental_catalog_identity_or_completion_invalid')
        all_catalogs.extend(catalogs_in(value))
    reads_path = Path(source_path).resolve().parent / 'reads.jsonl'
    if not reads_path.resolve(strict=True).is_relative_to(session) or reads_path.stat().st_size > 128 * 1024 * 1024:
        raise ValueError('plan_raw_artifact_invalid')
    raw = reads_path.read_bytes()
    provenance['artifacts'].append({'path': str(reads_path), 'sha256': hashlib.sha256(raw).hexdigest()})
    saved = SavedReads((json.loads(line) for line in raw.decode('utf-8-sig').splitlines() if line), state['game'], BUILD_ID)
    source_coordinator = source.get('provenance', {}).get('coordinator_before', {})
    if source_coordinator and source_coordinator.get('launch_token') != state['launch_token']:
        raise ValueError('source_coordinator_launch_token_changed')
    provenance['source_coordinator_nonce_recorded'] = bool(source_coordinator)
    provenance['launch_token'] = state['launch_token']
    return WatchPlan(source, saved, focus, all_catalogs, state['game'], state['session_id'],
                     state['launch_token'], max_age, provenance)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--state', type=Path, required=True)
    p.add_argument('--source-packet', type=Path, required=True, help='complete same-session full probe summary.json')
    p.add_argument('--focus-chain', type=Path, required=True, help='complete same-session Home navigation focus-chain summary')
    p.add_argument('--catalog', type=Path, action='append', default=[], help='same-session supplemental complete catalogs')
    p.add_argument('--collector', type=Path, required=True, help='explicit packet protocol collector; default binary is unchanged')
    p.add_argument('--output', type=Path, required=True, help='new directory')
    p.add_argument('--max-plan-age', type=float, default=300, help='seconds since oldest source completion; hard maximum 3600')
    p.add_argument('--max-requests', type=int, default=1800)
    p.add_argument('--max-seconds', type=float, default=15)
    p.add_argument('--iterations', type=int, default=1)
    p.add_argument('--interval', type=float, default=.25)
    args = p.parse_args(argv)
    if (not 1 <= args.iterations <= 60 or not math.isfinite(args.interval) or
            not 0 <= args.interval <= 5 or args.iterations * (args.max_seconds + args.interval) > 300):
        raise ValueError('watch_repetition_limit_invalid')
    limits = Limits(max_requests=args.max_requests, max_seconds=args.max_seconds)
    limits.validate()
    state, _, before = require_current_state(ROOT, args.state)
    plan = load_plan(args.source_packet, args.focus_chain, args.catalog, state, max_age=args.max_plan_age)
    args.output.mkdir(parents=True, exist_ok=False)
    report = {'schema': 1, 'kind': 'menu_watch_run', 'session_id': state['session_id'], 'game': state['game'],
              'build_id': BUILD_ID, 'product_eligible': False, 'provenance': plan.provenance,
              'coordinator_before': before, 'packets': [], 'complete': False}
    with (args.output / 'requests.jsonl').open('w', encoding='utf-8', newline='\n') as log:
        iteration = 0
        def emit(item):
            log.write(json.dumps({'iteration': iteration, **item}) + '\n')
            log.flush()
        try:
            latest, _, report['coordinator_before_open'] = require_current_state(ROOT, args.state)
            if state_key(latest) != state_key(state):
                raise ValueError('coordinator_changed_before_watch')
            with BatchWatchSession(args.collector, state['game'], BUILD_ID,
                                   output=args.output / 'reads.jsonl') as session:
                report['collector'] = {'path': str(args.collector.resolve()), 'sha256': session.digest}
                for iteration in range(1, args.iterations + 1):
                    latest, _, gate = require_current_state(ROOT, args.state)
                    if state_key(latest) != state_key(state):
                        raise ValueError('coordinator_changed_before_packet')
                    result = watch_once(session, plan, limits=limits, emit=emit)
                    report['packets'].append(result)
                    result['coordinator_before'] = gate
                    try:
                        latest, _, result['coordinator_after'] = require_current_state(ROOT, args.state)
                        if state_key(latest) != state_key(state):
                            raise ValueError('coordinator_changed_after_packet')
                    except Exception as error:
                        result.update({'packet_consistent': False, 'focused_candidate': None,
                                       'error': {'type': type(error).__name__, 'message': str(error)}})
                    (args.output / f'packet-{iteration:03d}.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
                    if not result['packet_consistent']:
                        break  # Never recover with an old packet or reuse pending bytes.
                    if iteration < args.iterations:
                        time.sleep(args.interval)
                report['complete'] = len(report['packets']) == args.iterations and all(x['packet_consistent'] for x in report['packets'])
        except Exception as error:
            report['error'] = {'type': type(error).__name__, 'message': str(error)}
            report['complete'] = False
    (args.output / 'summary.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'output': str(args.output.resolve()), 'complete': report['complete'],
                      'product_eligible': False, 'packets': len(report['packets']), 'error': report.get('error')}))
    return 0 if report['complete'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
