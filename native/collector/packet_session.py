"""Bounded read-only collector packet session and request-tracking primitives.

All reads are pure read-only inspections through ``elite_access.native_client``.
Pending bytes remain provisional until the matching packet end validates
mappings and owner anchors.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import struct
from threading import RLock
import time
import types

from elite_access.native_client import (
    BIN_MOD_REQ_STRUCT,
    BIN_READ_REQ_STRUCT,
    BIN_SCAN_REQ_STRUCT,
    FLAG_BATCH,
    FLAG_FAST,
    FLAG_HAS_VAR_BINDINGS,
    FLAG_SINGLE_READ,
    FLAG_SOFT,
    NativeReadError,
    NativeReadSession,
    OP_BEGIN,
    OP_BUNDLE,
    OP_CHASE,
    OP_DISCARD,
    OP_END,
    OP_MODULE,
    OP_OBJECT_BATCH,
    OP_READ,
    OP_READ_BATCH,
    OP_SCAN_VTABLE,
    OP_WALK_LIST,
    pack_binary_frame,
)
from .batching import pack_read_batch_groups, resolve_batch_limits


def number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError('invalid_integer')
    return int(value, 0) if isinstance(value, str) else value


def utc():
    return datetime.now(timezone.utc).isoformat()


def identity_key(identity):
    if (not isinstance(identity, dict) or type(identity.get('pid')) is not int or identity['pid'] <= 0 or
            type(identity.get('creation')) is not int or identity['creation'] <= 0 or
            not isinstance(identity.get('path'), str) or not Path(identity['path']).is_absolute()):
        raise ValueError('coordinator_identity_invalid')
    return identity['pid'], identity['creation'], str(Path(identity['path']).resolve()).casefold()



@dataclass(frozen=True)
class Limits:
    max_requests: int = 3200
    max_seconds: float = 90
    max_nodes: int = 192
    max_depth: int = 24
    max_children: int = 64
    max_string_bytes: int = 256
    max_paragraphs: int = 32
    max_text_units: int = 2048
    max_trait_depth: int = 16

    def validate(self):
        if (not 64 <= self.max_requests <= 12000 or not 1 <= self.max_seconds <= 300 or
                not 8 <= self.max_nodes <= 512 or not 1 <= self.max_depth <= 64 or
                not 1 <= self.max_children <= 256 or not 1 <= self.max_string_bytes <= 4096 or
                not 1 <= self.max_paragraphs <= 256 or not 1 <= self.max_text_units <= 2048 or
                not 1 <= self.max_trait_depth <= 16):
            raise ValueError('probe_limits_invalid')


def _noop_emit(_record):
    return None


_NOOP_LAMBDA = lambda _record: None
# Compare semantic code flags (reject *args, **kwargs, generators, coroutines) while
# ignoring CO_NESTED (0x10), CO_NOFREE (0x40), and module __future__ compiler flags.
_NOOP_FLAGS_MASK = 0x3FF & ~0x10 & ~0x40


def _is_noop_emit(fn) -> bool:
    if fn is None or fn is _noop_emit:
        return True
    if not isinstance(fn, types.FunctionType):
        return False
    code = getattr(fn, '__code__', None)
    if code is None or getattr(fn, '__closure__', None):
        return False
    ref = _NOOP_LAMBDA.__code__
    return (
        code.co_code == ref.co_code
        and code.co_consts == ref.co_consts
        and code.co_names == ()
        and code.co_argcount == 1
        and code.co_kwonlyargcount == 0
        and (code.co_flags & _NOOP_FLAGS_MASK) == (ref.co_flags & _NOOP_FLAGS_MASK)
    )


class PacketReads:
    """Log every attempted request before delivery, retaining exact comparison data."""

    def __init__(self, session, limits, emit=None):
        self.session, self.limits = session, limits
        self.emit = _noop_emit if _is_noop_emit(emit) else emit
        self.started = time.monotonic()
        self.count, self.phase = 0, 'discovery'
        self.saved, self.objects = {}, {}

    def call(self, kind, args, action):
        self.count += 1
        emit = self.emit
        if emit is None or emit is _noop_emit:
            if self.count > self.limits.max_requests:
                raise ValueError('request_budget_exceeded')
            if time.monotonic() - self.started > self.limits.max_seconds:
                raise ValueError('time_budget_exceeded')
            value = action()
            if time.monotonic() - self.started > self.limits.max_seconds:
                raise ValueError('time_budget_exceeded_after_request')
            return value
        logged_args = list(args) if kind == 'read' and isinstance(args, tuple) else args
        request = {'request_id': self.count, 'at': utc(), 'phase': self.phase,
                   'kind': kind, 'request': logged_args,
                   'collector_command_id_expected': getattr(self.session, 'command_id', 0) + 1}
        emit({**request, 'event': 'attempt'})
        try:
            if self.count > self.limits.max_requests:
                raise ValueError('request_budget_exceeded')
            if time.monotonic() - self.started > self.limits.max_seconds:
                raise ValueError('time_budget_exceeded')
            value = action()
            if time.monotonic() - self.started > self.limits.max_seconds:
                raise ValueError('time_budget_exceeded_after_request')
        except Exception as error:
            emit({**request, 'event': 'failed', 'error': str(error), 'error_type': type(error).__name__})
            raise
        emit({**request, 'event': 'completed'})
        return value

    def read(self, address, size, owner_slot, expected_owner, span):
        key = (address, size, owner_slot, expected_owner, span)
        batch_queue = getattr(self, '_batch_read_queue', None)
        if batch_queue:
            queued_key, value = batch_queue.pop(0)
            if queued_key != key:
                raise ValueError('batch_read_queue_key_mismatch')
            if len(value) != size:
                raise ValueError('short_read')
            if key in self.saved and self.saved[key] != value:
                raise ValueError(f'packet_value_changed:{hex(address)}:{size}')
            self.saved[key] = value
            return value
        def checked():
            value = self.session.read(*key)
            if len(value) != size:
                raise ValueError('short_read')
            if key in self.saved and self.saved[key] != value:
                raise ValueError(f'packet_value_changed:{hex(address)}:{size}')
            self.saved[key] = value
            return value
        return self.call('read', key, checked)

    def read_many(self, keys):
        """Read bounded owned ranges using session.read_batch when supported, else sequential."""
        keys = tuple(keys)
        if not keys:
            return ()
        if len(keys) == 1:
            return (self.read(*keys[0]),)
        check_abort = getattr(self, '_check_abort', None)
        if callable(check_abort):
            check_abort()
        session = self.session
        use_batch = (
            getattr(session, 'supports_read_batch', False) is True
            and callable(getattr(session, 'read_batch', None))
            and not getattr(self, '_batch_read_queue', None)
            and not getattr(self, '_abc_namespace_minimum', None)
        )
        if not use_batch:
            return tuple(self.read(*key) for key in keys)

        can_reuse = self.phase == 'discovery' and type(self).read is not PacketReads.read
        if can_reuse:
            missing = []
            missing_seen = set()
            for key in keys:
                if key not in self.saved and key not in missing_seen:
                    missing_seen.add(key)
                    missing.append(key)
            if not missing:
                return tuple(self.saved[key] for key in keys)
            if len(missing) == 1:
                self.read(*missing[0])
                return tuple(self.saved[key] for key in keys)
            to_fetch = missing
        else:
            to_fetch = list(keys)

        max_items, max_bytes, max_chars = resolve_batch_limits(session)
        groups = pack_read_batch_groups(
            to_fetch,
            max_items=max_items,
            max_batch_bytes=max_bytes,
            max_line_chars=max_chars,
        )
        fetched = []
        for group_tuple in groups:
            if callable(check_abort):
                check_abort()
            if len(group_tuple) == 1:
                fetched.append(self.read(*group_tuple[0]))
            else:
                def checked_batch(g=group_tuple):
                    raws = session.read_batch(g)
                    if len(raws) != len(g):
                        raise ValueError('batch_read_count_mismatch')
                    for k, val in zip(g, raws):
                        if len(val) != k[1]:
                            raise ValueError('short_read')
                        if k in self.saved and self.saved[k] != val:
                            raise ValueError(f'packet_value_changed:{hex(k[0])}:{k[1]}')
                        self.saved[k] = val
                    return raws

                fetched.extend(self.call('read_batch', [len(group_tuple)], checked_batch))

        if can_reuse:
            return tuple(self.saved[key] for key in keys)
        return tuple(fetched)

    def object_fields(self, address, vtable_rva, fields):
        fields = tuple(fields)
        key = (address, vtable_rva, fields)
        def checked():
            value = self.session.object_fields(address, vtable_rva, fields)
            if key in self.objects and self.objects[key] != value:
                raise ValueError(f'packet_object_changed:{hex(address)}')
            self.objects[key] = value
            return value
        return self.call('object', {'address': address, 'vtable_rva': vtable_rva, 'fields': fields}, checked)

    def recheck(self):
        self.phase = 'end_recheck'
        self._recheck_group('read', tuple(self.saved), self.read)
        self._recheck_group('object', tuple(self.objects), self.object_fields)

    def _recheck_group(self, kind, keys, read):
        """Only an already-discovered, ordered group may be sent ahead."""
        pipeline = getattr(self.session, 'pipeline_reads', None)
        window = getattr(self.session, 'max_pipeline_reads', 0)
        if not callable(pipeline) or type(window) is not int or window < 2:
            for key in keys:
                read(*key)
            return

        offset = 0
        while offset < len(keys):
            size = min(window, len(keys) - offset, self.limits.max_requests - self.count)
            if size < 2 or time.monotonic() - self.started >= self.limits.max_seconds:
                # Preserve per-request attempt/failure logging at the budget
                # boundary without sending any excess commands to the collector.
                read(*keys[offset])
                offset += 1
                continue
            group = keys[offset:offset + size]
            with pipeline(tuple((kind, key) for key in group)) as dispatched:
                if dispatched and self.emit is not None and self.emit is not _noop_emit:
                    self.emit({'event': 'dispatched', 'kind': 'pipeline', 'phase': self.phase,
                               'first_command_id_expected': self.session.command_id + 1,
                               'request_count': size})
                for key in group:
                    read(*key)
            offset += size


_FAST_DISCARD_REASONS = (
    'owner_anchor_mismatch', 'object_vtable_mismatch',
    'unstable_double_read', 'packet_anchor_changed',
    'read_failed_or_partial', 'packet_time_limit_exceeded',
    'bundle_binding_invalid_pointer', 'bundle_binding_overflow',
    'chase_invalid_pointer', 'chase_backlink_mismatch',
    'chase_index_out_of_bounds',
)


def _is_bundle_binding(value) -> bool:
    return isinstance(value, dict) and 'ref_op' in value and 'byte_off' in value


def _validate_binding_dict(value: dict, slot: int) -> tuple[int, int, int, int, int]:
    ref_op = value.get('ref_op')
    ref_item = value.get('ref_item', 0)
    byte_off = value.get('byte_off')
    add_signed = value.get('add', 0)
    if (type(ref_op) is not int or ref_op < 0 or type(ref_item) is not int or ref_item < 0
            or type(byte_off) is not int or byte_off < 0 or type(add_signed) is not int):
        raise ValueError('bundle_binding_invalid')
    return (slot, ref_op, ref_item, byte_off, add_signed)


def _extract_bytes(val, hex_val) -> bytes:
    if isinstance(val, bytes):
        return val
    if isinstance(val, (bytearray, memoryview)):
        return bytes(val)
    return bytes.fromhex(hex_val)


class PacketAnchorChanged(NativeReadError):
    """The collector discarded this packet and stayed ready for a new one."""

    def __init__(self, packet_id, reason='packet_anchor_changed_at_end', *, failed_op_index=None):
        super().__init__(reason)
        self.packet_id = packet_id
        self.reason = reason
        self.failed_op_index = failed_op_index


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
        return super()._greeting()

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
    def supports_object_batch_soft(self) -> bool:
        greeting = self._greeting()
        return (
            greeting is not None
            and greeting.get('object_batch_protocol') == 1
            and greeting.get('object_batch_soft') is True
        )

    @property
    def supports_read_batch_soft(self) -> bool:
        greeting = self._greeting()
        return greeting is not None and greeting.get('read_batch_soft_protocol') == 1

    @property
    def supports_read_single(self) -> bool:
        greeting = self._greeting()
        return greeting is not None and greeting.get('read_single_protocol') == 1

    @property
    def supports_chase(self) -> bool:
        greeting = self._greeting()
        return greeting is not None and greeting.get('chase_protocol') == 1

    @property
    def supports_walk_list(self) -> bool:
        greeting = self._greeting()
        return greeting is not None and greeting.get('walk_list_protocol') == 1

    @property
    def supports_bundle(self) -> bool:
        greeting = self._greeting()
        return greeting is not None and greeting.get('bundle_protocol') == 1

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

    def _handle_exchange_response(
        self,
        item,
        kind,
        *,
        is_end_retry: bool = False,
        is_pipelined: bool = False,
        allow_bundle_discard: bool = False,
    ):
        payload = item['payload']
        if payload.get('command_id') != self.command_id:
            raise NativeReadError('collector_response_out_of_order')
        if (item.get('kind') == 'native_packet_discarded'
                and getattr(self, '_packet_fast_mode', False)
                and self.packet_id is not None
                and not is_pipelined
                and payload.get('reason') in _FAST_DISCARD_REASONS):
            false_fields = ('pending', 'validated', 'product_eligible', 'atomic_snapshot', 'aba_excluded')
            if (not self._identity_matches(payload) or type(payload.get('packet_id')) is not int
                    or payload['packet_id'] != self.packet_id
                    or payload.get('packet_invalidated') is not True
                    or payload.get('runtime_semantics') is not None
                    or any(payload.get(field) is not False for field in false_fields)):
                raise NativeReadError('collector_discarded_fast_packet_mismatch')
            packet, self.packet_id = self.packet_id, None
            self._packet_fast_mode = False
            raise PacketAnchorChanged(
                packet,
                payload['reason'],
                failed_op_index=payload.get('failed_op_index'),
            )
        if item.get('kind') == 'native_packet_discarded' and is_end_retry:
            mismatch = payload.get('anchor_mismatch')
            false_fields = ('pending', 'validated', 'product_eligible', 'atomic_snapshot', 'aba_excluded')
            if (self.packet_id is None or is_pipelined or kind != 'native_packet_finished' or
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
        if item.get('kind') == 'native_packet_discarded' and allow_bundle_discard:
            false_fields = ('pending', 'validated', 'product_eligible', 'atomic_snapshot', 'aba_excluded')
            reason = payload.get('reason')
            if (self.packet_id is not None or is_pipelined or
                    not self._identity_matches(payload) or type(payload.get('packet_id')) is not int or
                    payload['packet_id'] != self.command_id or
                    payload.get('packet_invalidated') is not True or payload.get('runtime_semantics') is not None or
                    any(payload.get(field) is not False for field in false_fields)):
                raise NativeReadError('collector_discarded_bundle_mismatch')
            if reason == 'packet_anchor_changed_at_end':
                mismatch = payload.get('anchor_mismatch')
                if not isinstance(mismatch, dict) or mismatch.get('phase') != 'packet_end':
                    raise NativeReadError('collector_discarded_packet_mismatch')
                try:
                    slot, expected, observed = (number(mismatch[key])
                        for key in ('owner_slot', 'expected_owner', 'observed_owner'))
                except (KeyError, ValueError) as error:
                    raise NativeReadError('collector_discarded_anchor_invalid') from error
                if not (0 < slot < 2**64 and 0 < expected < 2**64 and 0 <= observed < 2**64
                        and expected != observed):
                    raise NativeReadError('collector_discarded_anchor_invalid')
            elif reason not in _FAST_DISCARD_REASONS:
                raise NativeReadError('collector_discarded_bundle_mismatch')
            raise PacketAnchorChanged(
                payload['packet_id'],
                reason,
                failed_op_index=payload.get('failed_op_index'),
            )
        if item.get('kind') == 'native_error':
            raise NativeReadError(payload.get('reason', 'native_error'))
        if item.get('kind') != kind:
            raise NativeReadError('collector_packet_record_kind_mismatch')
        return payload

    def _exchange(self, line, kind, *, allow_bundle_discard: bool = False):
        with self.lock:
            if self.closed or self.child is None or self.child.poll() is not None:
                raise NativeReadError('collector_not_running')
            if self.connection_failed:
                raise NativeReadError('collector_connection_failed')
            self.command_id += 1
            try:
                pipelined = getattr(self, '_pipelined', None)
                if pipelined is None:
                    wire_line = line + '\n'
                    self.child.stdin.write(
                        wire_line.encode('utf-8')
                        if isinstance(self.child.stdin, (io.BufferedIOBase, io.RawIOBase))
                        else wire_line
                    )
                    self.child.stdin.flush()
                elif not pipelined or pipelined.popleft() != line:
                    raise NativeReadError('collector_pipeline_command_mismatch')
                item = self._next()  # Logs the original pending kind, unchanged.
                return self._handle_exchange_response(
                    item,
                    kind,
                    is_end_retry=(line == f'end_retry {self.packet_id}'),
                    is_pipelined=(pipelined is not None),
                    allow_bundle_discard=allow_bundle_discard,
                )
            except PacketAnchorChanged:
                raise
            except Exception:
                self.connection_failed = True
                raise

    def _exchange_binary(
        self,
        opcode: int,
        flags: int,
        body: bytes,
        kind: str,
        *,
        is_end_retry: bool = False,
        allow_bundle_discard: bool = False,
    ):
        with self.lock:
            if self.closed or self.child is None or self.child.poll() is not None:
                raise NativeReadError('collector_not_running')
            if self.connection_failed:
                raise NativeReadError('collector_connection_failed')
            if getattr(self, '_pipelined', None) is not None:
                raise NativeReadError('collector_pipeline_command_mismatch')
            self.command_id += 1
            frame = pack_binary_frame(opcode, flags, self.command_id, body)
            try:
                self.child.stdin.write(frame)
                self.child.stdin.flush()
                item = self._next()
                return self._handle_exchange_response(
                    item,
                    kind,
                    is_end_retry=is_end_retry,
                    allow_bundle_discard=allow_bundle_discard,
                )
            except PacketAnchorChanged:
                raise
            except Exception:
                self.connection_failed = True
                raise

    @contextmanager
    def _pipeline(self, lines):
        """Send bounded ordinary packet reads; consume each via its usual decoder."""
        with self.lock:
            if getattr(self, '_binary_active', False):
                yield False
                return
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
                wire_text = '\n'.join(lines) + '\n'
                self.child.stdin.write(
                    wire_text.encode('utf-8')
                    if isinstance(self.child.stdin, (io.BufferedIOBase, io.RawIOBase))
                    else wire_text
                )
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
        if getattr(self, '_binary_active', False):
            value = self._exchange_binary(
                OP_BEGIN,
                FLAG_FAST if use_fast else 0,
                struct.pack('<II', max_commands, max_elapsed_ms),
                'native_packet_started',
            )
        else:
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

    def _validate_read_args(self, address, size, owner_slot, expected_owner, span):
        values = (address, size, owner_slot, expected_owner, span)
        if (self.packet_id is None or any(type(value) is not int for value in values) or
                min(address, owner_slot, expected_owner) <= 0 or
                not 1 <= size <= self.effective_max_read_size or
                not 1 <= span <= self.effective_max_owner_span or
                address < expected_owner or address + size > expected_owner + span or
                max(address + size, owner_slot + 8, expected_owner + span) >= 2**64):
            raise ValueError('watch_read_invalid')
        return values

    def _read_line(self, address, size, owner_slot, expected_owner, span):
        values = self._validate_read_args(address, size, owner_slot, expected_owner, span)
        return 'read ' + ' '.join(map(str, values))

    def read(self, address, size, owner_slot, expected_owner, span):
        if getattr(self, '_binary_active', False):
            self._validate_read_args(address, size, owner_slot, expected_owner, span)
            p = self._exchange_binary(
                OP_READ,
                0,
                BIN_READ_REQ_STRUCT.pack(address, size, owner_slot, expected_owner, span),
                'native_pending_sample',
            )
        else:
            line = self._read_line(address, size, owner_slot, expected_owner, span)
            p = self._exchange(line, 'native_pending_sample')
        try:
            self._pending(p)
            if (number(p['address']) != address or p.get('size') != size or
                    number(p['owner_address']) != owner_slot or
                    number(p['expected_owner']) != expected_owner or
                    p.get('double_read_equal') is not True or p.get('owner_anchor_checked') is not True):
                raise ValueError('sample_shape')
            raw = _extract_bytes(p.get('bytes'), p.get('bytes_hex'))
            if len(raw) != size:
                raise ValueError('sample_size')
            return raw
        except Exception as error:
            self.connection_failed = True
            raise NativeReadError('collector_pending_sample_mismatch') from error

    def read_single(self, address, size, owner_slot, expected_owner, span, *, single_read: bool = False):
        """Opt-in single-read for <=64B records in fastMode with explicit torn-read metadata."""
        if single_read is not True:
            raise ValueError('single_read_opt_in_required')
        if not self.supports_read_single or not getattr(self, '_packet_fast_mode', False):
            raise ValueError('single_read_unavailable')
        if type(size) is int and size > 64:
            raise ValueError('single_read_size_exceeds_64')
        if getattr(self, '_binary_active', False):
            self._validate_read_args(address, size, owner_slot, expected_owner, span)
            p = self._exchange_binary(
                OP_READ,
                FLAG_SINGLE_READ,
                BIN_READ_REQ_STRUCT.pack(address, size, owner_slot, expected_owner, span),
                'native_pending_sample',
            )
        else:
            read_line = self._read_line(address, size, owner_slot, expected_owner, span)
            p = self._exchange('read_single ' + read_line[5:], 'native_pending_sample')
        try:
            self._pending(p)
            if (number(p['address']) != address or p.get('size') != size or
                    number(p['owner_address']) != owner_slot or
                    number(p['expected_owner']) != expected_owner or
                    p.get('single_read') is not True or
                    p.get('double_read_equal') is not False or
                    p.get('torn_read_possible') is not True or
                    p.get('owner_anchor_checked') is not True):
                raise ValueError('sample_shape')
            raw = _extract_bytes(p.get('bytes'), p.get('bytes_hex'))
            if len(raw) != size:
                raise ValueError('sample_size')
            return raw
        except Exception as error:
            self.connection_failed = True
            raise NativeReadError('collector_pending_sample_mismatch') from error

    def _read_batch_token(self, address, size, owner_slot, expected_owner, span):
        self._validate_read_args(address, size, owner_slot, expected_owner, span)
        return f'{address:#x}:{size}:{owner_slot:#x}:{expected_owner:#x}:{span:#x}'

    def read_batch(self, requests, *, single_read: bool = False):
        """Read 1..64 bounded owned ranges in a single packet command."""
        if type(single_read) is not bool:
            raise ValueError('watch_read_invalid')
        if single_read and (not self.supports_read_single or not getattr(self, '_packet_fast_mode', False)):
            raise ValueError('single_read_unavailable')
        if not requests or len(requests) > self.max_read_batch_items:
            raise ValueError('watch_read_batch_size_invalid')
        binary_active = bool(getattr(self, '_binary_active', False))
        tokens = None if binary_active else []
        total_bytes = 0
        for req in requests:
            if type(req) is not tuple or len(req) != 5:
                raise ValueError('watch_read_invalid')
            if single_read and type(req[1]) is int and req[1] > 64:
                raise ValueError('single_read_size_exceeds_64')
            if binary_active:
                self._validate_read_args(*req)
            else:
                tokens.append(self._read_batch_token(*req))
            total_bytes += req[1]
        if total_bytes > self.effective_max_batch_bytes:
            raise ValueError('watch_read_batch_bytes_invalid')
        if binary_active:
            body = struct.pack('<H', len(requests)) + b''.join(
                BIN_READ_REQ_STRUCT.pack(*req) for req in requests
            )
            p = self._exchange_binary(
                OP_READ_BATCH,
                FLAG_SINGLE_READ if single_read else 0,
                body,
                'native_pending_batch_sample',
            )
        else:
            prefix = 'read_batch single=1 ' if single_read else 'read_batch '
            line = prefix + ' '.join(tokens)
            if len(line) > self.max_read_batch_line_chars:
                raise ValueError('watch_read_batch_line_too_long')
            p = self._exchange(line, 'native_pending_batch_sample')
        try:
            self._pending(p)
            items_bytes = p.get('items_bytes')
            items = items_bytes if isinstance(items_bytes, list) else p.get('items')
            if single_read:
                read_flags_ok = (
                    p.get('single_read') is True
                    and p.get('double_read_equal') is False
                    and p.get('torn_read_possible') is True
                )
            else:
                read_flags_ok = p.get('double_read_equal') is True
            if (p.get('count') != len(requests) or type(items) is not list or len(items) != len(requests)
                    or not read_flags_ok or p.get('owner_anchor_checked') is not True
                    or p.get('object_lifetime') != 'unproven' or p.get('runtime_semantics') is not None
                    or p.get('atomic_snapshot') is not False):
                raise ValueError('batch_sample_shape')
            if isinstance(items_bytes, list):
                for req, raw in zip(requests, items_bytes):
                    if type(raw) is not bytes:
                        raise ValueError('batch_sample_item_type')
                    if len(raw) != req[1]:
                        raise ValueError('batch_sample_item_size')
                return tuple(items_bytes)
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

    def read_batch_soft(self, requests):
        """Read owned ranges in fast mode with per-item soft failure isolation."""
        if self.packet_id is None or not requests:
            raise ValueError('watch_read_batch_size_invalid')
        if not getattr(self, '_packet_fast_mode', False):
            raise ValueError('read_batch_soft_requires_fast_mode')
        binary_active = bool(getattr(self, '_binary_active', False))
        max_items, max_bytes, max_chars = resolve_batch_limits(self)
        validated = []
        for req in requests:
            if type(req) is not tuple or len(req) != 5:
                raise ValueError('watch_read_invalid')
            if binary_active:
                self._validate_read_args(*req)
                if req[1] > max_bytes:
                    raise ValueError('watch_read_batch_line_too_long')
                validated.append((req, None))
            else:
                tok = self._read_batch_token(*req)
                if req[1] > max_bytes or 15 + 1 + len(tok) > max_chars:
                    raise ValueError('watch_read_batch_line_too_long')
                validated.append((req, tok))

        chunks = []
        chunk = []
        chunk_bytes = 0
        line_chars = 15  # len('read_batch_soft')
        for req, tok in validated:
            tok_len = 0 if binary_active else (1 + len(tok))
            if chunk and (
                len(chunk) >= max_items
                or chunk_bytes + req[1] > max_bytes
                or (not binary_active and line_chars + tok_len > max_chars)
            ):
                chunks.append(chunk)
                chunk = []
                chunk_bytes = 0
                line_chars = 15
            chunk.append((req, tok))
            chunk_bytes += req[1]
            line_chars += tok_len
        if chunk:
            chunks.append(chunk)

        results = []
        for grp in chunks:
            if binary_active:
                body = struct.pack('<H', len(grp)) + b''.join(
                    BIN_READ_REQ_STRUCT.pack(*req) for req, _ in grp
                )
                p = self._exchange_binary(OP_READ_BATCH, FLAG_SOFT, body, 'native_pending_batch_soft_sample')
            else:
                line = 'read_batch_soft ' + ' '.join(tok for _, tok in grp)
                p = self._exchange(line, 'native_pending_batch_soft_sample')
            try:
                self._pending(p)
                items = p.get('items')
                if (p.get('count') != len(grp) or type(items) is not list or len(items) != len(grp)
                        or p.get('double_read_equal') is not True or p.get('owner_anchor_checked') is not True
                        or p.get('object_lifetime') != 'unproven' or p.get('runtime_semantics') is not None
                        or p.get('atomic_snapshot') is not False):
                    raise ValueError('batch_soft_sample_shape')
                for (req, _tok), item in zip(grp, items):
                    if type(item) is tuple and len(item) == 2 and type(item[0]) is bool:
                        ok, val = item
                        if ok:
                            if type(val) is not bytes:
                                raise ValueError('batch_soft_item_bytes_type')
                            if len(val) != req[1]:
                                raise ValueError('batch_soft_item_size')
                            results.append((True, val))
                        else:
                            if type(val) is not str or not val:
                                raise ValueError('batch_soft_item_error')
                            results.append((False, val))
                    elif type(item) is dict:
                        ok = item.get('ok')
                        if ok is True:
                            hex_str = item.get('bytes_hex')
                            if type(hex_str) is not str:
                                raise ValueError('batch_soft_item_bytes_type')
                            raw = bytes.fromhex(hex_str)
                            if len(raw) != req[1]:
                                raise ValueError('batch_soft_item_size')
                            results.append((True, raw))
                        elif ok is False:
                            err = item.get('error')
                            if type(err) is not str or not err:
                                raise ValueError('batch_soft_item_error')
                            results.append((False, err))
                        else:
                            raise ValueError('batch_soft_item_ok')
                    else:
                        raise ValueError('batch_soft_item_type')
            except Exception as error:
                self.connection_failed = True
                raise NativeReadError('collector_pending_batch_soft_sample_mismatch') from error
        return tuple(results)

    def _validate_object_args(self, address, vtable_rva, fields):
        if (self.packet_id is None or not 0 < address < 2**64 or not 0 <= vtable_rva < 2**64 or
                not 1 <= len(fields) <= 64 or len(set(fields)) != len(fields) or
                sum(size for _, size in fields) > 4096 or any(
                    not 0 <= offset <= 1048576 or not 1 <= size <= 4096 or
                    offset + size > 1048576 or address + offset + size >= 2**64
                    for offset, size in fields)):
            raise ValueError('watch_object_invalid')

    def _object_line(self, address, vtable_rva, fields):
        self._validate_object_args(address, vtable_rva, fields)
        return f'object {address} {vtable_rva} ' + ' '.join(f'{offset}:{size}' for offset, size in fields)

    def object_batch(self, requests, *, soft: bool = False):
        """Read bounded object field snapshots in chunks, with optional soft failure isolation."""
        if type(soft) is not bool or self.packet_id is None or not requests:
            raise ValueError('watch_object_batch_invalid')
        if soft and not getattr(self, '_packet_fast_mode', False):
            raise ValueError('object_batch_soft_requires_fast_mode')
        binary_active = bool(getattr(self, '_binary_active', False))
        max_items, max_bytes, max_chars = resolve_batch_limits(self)
        prefix = 'object_batch soft=1' if soft else 'object_batch'
        prefix_len = len(prefix)
        normalized = []
        for req in requests:
            if type(req) is not tuple or len(req) != 3:
                raise ValueError('watch_object_invalid')
            address, vtable_rva, raw_fields = req
            if type(address) is not int or type(vtable_rva) is not int:
                raise ValueError('watch_object_invalid')
            fields = tuple((number(offset), number(size)) for offset, size in raw_fields)
            obj_bytes = sum(size for _, size in fields)
            if (not 0 < address < 2**64 or not 0 <= vtable_rva < 2**64 or
                    not 1 <= len(fields) <= 64 or len(set(fields)) != len(fields) or
                    obj_bytes > 4096 or obj_bytes > max_bytes or any(
                        not 0 <= offset <= 1048576 or not 1 <= size <= 4096 or
                        offset + size > 1048576 or address + offset + size >= 2**64
                        for offset, size in fields)):
                raise ValueError('watch_object_invalid')
            if binary_active:
                tok = None
            else:
                tok = f'{address:#x}:{vtable_rva:#x}:' + ','.join(f'{offset:#x}:{size}' for offset, size in fields)
                if prefix_len + 1 + len(tok) > max_chars:
                    raise ValueError('watch_object_batch_line_too_long')
            normalized.append((address, vtable_rva, fields, obj_bytes, tok))

        chunks = []
        chunk = []
        chunk_fields = 0
        chunk_bytes = 0
        line_chars = prefix_len
        for entry in normalized:
            _addr, _vt, fields, obj_bytes, tok = entry
            tok_len = 0 if binary_active else (1 + len(tok))
            if chunk and (
                len(chunk) >= max_items
                or chunk_fields + len(fields) > 64
                or chunk_bytes + obj_bytes > max_bytes
                or (not binary_active and line_chars + tok_len > max_chars)
            ):
                chunks.append(chunk)
                chunk = []
                chunk_fields = 0
                chunk_bytes = 0
                line_chars = prefix_len
            chunk.append(entry)
            chunk_fields += len(fields)
            chunk_bytes += obj_bytes
            line_chars += tok_len
        if chunk:
            chunks.append(chunk)

        results = []
        for grp in chunks:
            if binary_active:
                parts = [struct.pack('<H', len(grp))]
                for address, vtable_rva, fields, _ob, _tok in grp:
                    parts.append(struct.pack('<QQH', address, vtable_rva, len(fields)))
                    for off, sz in fields:
                        parts.append(struct.pack('<II', off, sz))
                p = self._exchange_binary(
                    OP_OBJECT_BATCH,
                    FLAG_BATCH | (FLAG_SOFT if soft else 0),
                    b''.join(parts),
                    'native_pending_object_batch',
                )
            else:
                line = prefix + ' ' + ' '.join(item[4] for item in grp)
                p = self._exchange(line, 'native_pending_object_batch')
            try:
                self._pending(p)
                items = p.get('items')
                if (p.get('soft') is not soft or p.get('count') != len(grp) or
                        type(items) is not list or len(items) != len(grp) or
                        p.get('vtable_checked_per_field') is not True or
                        p.get('atomic_snapshot') is not False or
                        p.get('owner_proven') is not False or
                        p.get('runtime_semantics') is not None):
                    raise ValueError('object_batch_shape')
                for (address, vtable_rva, fields, _ob, _tok), item in zip(grp, items):
                    if type(item) is not dict:
                        raise ValueError('object_batch_item_type')
                    ok = item.get('ok')
                    if ok is False:
                        if not soft:
                            raise ValueError('object_batch_unexpected_soft_failure')
                        err = item.get('error')
                        if type(err) is not str or not err:
                            raise ValueError('object_batch_item_error')
                        results.append((False, err))
                        continue
                    if ok is not True or item.get('error') is not None:
                        raise ValueError('object_batch_item_ok')
                    if 'object_address' in item and number(item['object_address']) != address:
                        raise ValueError('object_batch_item_address')
                    if 'vtable_rva' in item and number(item['vtable_rva']) != vtable_rva:
                        raise ValueError('object_batch_item_vtable')
                    raw_fields_out = item.get('fields')
                    if type(raw_fields_out) is not list or len(raw_fields_out) != len(fields):
                        raise ValueError('object_batch_item_fields')
                    field_map = {}
                    for key, field in zip(fields, raw_fields_out):
                        if ((number(field['offset']), field['size']) != key or
                                field.get('error') is not None or field.get('stable') is not True):
                            raise ValueError('object_field_unstable')
                        first = _extract_bytes(field.get('first_bytes'), field.get('first_hex'))
                        if field.get('second_bytes') is not None or field.get('second_hex') is not None:
                            second = _extract_bytes(field.get('second_bytes'), field.get('second_hex'))
                            if first != second:
                                raise ValueError('object_field_bytes')
                        if len(first) != key[1]:
                            raise ValueError('object_field_bytes')
                        field_map[key] = first
                    results.append((True, field_map))
            except Exception as error:
                self.connection_failed = True
                raise NativeReadError('collector_pending_object_batch_mismatch') from error
        return tuple(results)

    def object_fields(self, address, vtable_rva, fields):
        fields = tuple((number(offset), number(size)) for offset, size in fields)
        if getattr(self, '_binary_active', False):
            self._validate_object_args(address, vtable_rva, fields)
            parts = [struct.pack('<HQQH', 1, address, vtable_rva, len(fields))]
            for off, sz in fields:
                parts.append(struct.pack('<II', off, sz))
            p = self._exchange_binary(OP_OBJECT_BATCH, 0, b''.join(parts), 'native_pending_object_snapshot')
        else:
            line = self._object_line(address, vtable_rva, fields)
            p = self._exchange(line, 'native_pending_object_snapshot')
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
                first = _extract_bytes(field.get('first_bytes'), field.get('first_hex'))
                if field.get('second_bytes') is not None or field.get('second_hex') is not None:
                    second = _extract_bytes(field.get('second_bytes'), field.get('second_hex'))
                    if first != second:
                        raise ValueError('object_field_bytes')
                if len(first) != key[1]:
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
        if getattr(self, '_binary_active', False):
            body = BIN_SCAN_REQ_STRUCT.pack(
                vtable_rva,
                max_hits,
                max_ms,
                0 if start is None else 1,
                0 if start is None else start,
            )
            p = self._exchange_binary(OP_SCAN_VTABLE, 0, body, 'native_vtable_scan')
        else:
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
            if getattr(self, '_binary_active', False):
                p = self._exchange_binary(OP_DISCARD, 0, struct.pack('<Q', packet), 'native_packet_discarded')
            else:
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
        if getattr(self, '_binary_active', False):
            p = self._exchange_binary(
                OP_END,
                FLAG_FAST if verb == 'end_retry' else 0,
                struct.pack('<Q', packet),
                'native_packet_finished',
                is_end_retry=(verb == 'end_retry'),
            )
        else:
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

    def _build_chase_op(self, spec: dict, *, binary_mode: bool):
        if not isinstance(spec, dict):
            raise ValueError('chase_spec_invalid')
        start_kind = spec.get('start_kind', 'heap')
        if start_kind not in ('heap', 'module_rva'):
            raise ValueError('chase_start_kind_invalid')
        soft = spec.get('soft', False)
        double_read = spec.get('double_read', True)
        repeat = spec.get('repeat', False)
        allow_unaligned = spec.get('allow_unaligned', False)
        if any(type(flag) is not bool for flag in (soft, double_read, repeat, allow_unaligned)):
            raise ValueError('chase_flag_invalid')
        max_hops = spec.get('max_hops')
        if type(max_hops) is not int or not 1 <= max_hops <= 64:
            raise ValueError('chase_max_hops_invalid')
        steps = spec.get('steps')
        if not isinstance(steps, (list, tuple)) or not 1 <= len(steps) <= 64:
            raise ValueError('chase_steps_invalid')

        bindings = []
        max_span = self.effective_max_owner_span
        if start_kind == 'heap':
            start_raw = spec.get('start_addr')
            slot_raw = spec.get('owner_slot')
            owner_raw = spec.get('expected_owner')
            start_span = spec.get('span')
            if type(start_span) is not int or not 1 <= start_span <= max_span:
                raise ValueError('chase_span_invalid')
            if _is_bundle_binding(start_raw):
                bindings.append(_validate_binding_dict(start_raw, 0))
                start_val = 0
            elif type(start_raw) is int and 0 < start_raw < 2**64:
                start_val = start_raw
            else:
                raise ValueError('chase_start_addr_invalid')
            if _is_bundle_binding(slot_raw):
                bindings.append(_validate_binding_dict(slot_raw, 1))
                slot_val = 0
            elif type(slot_raw) is int and 0 < slot_raw < 2**64:
                slot_val = slot_raw
            else:
                raise ValueError('chase_owner_slot_invalid')
            if _is_bundle_binding(owner_raw):
                bindings.append(_validate_binding_dict(owner_raw, 2))
                owner_val = 0
            elif type(owner_raw) is int and 0 < owner_raw < 2**64:
                owner_val = owner_raw
            else:
                raise ValueError('chase_expected_owner_invalid')
            json_op = {
                'start_kind': 'heap',
                'start_addr': start_raw,
                'owner_slot': slot_raw,
                'expected_owner': owner_raw,
                'span': start_span,
            }
        else:
            rva = spec.get('rva')
            if type(rva) is not int or not 0 <= rva < 2**64:
                raise ValueError('chase_rva_invalid')
            start_val, slot_val, owner_val, start_span = rva, 0, 0, 0
            json_op = {'start_kind': 'module_rva', 'rva': rva}

        stop_raw = spec.get('stop_addr', 0)
        if _is_bundle_binding(stop_raw):
            bindings.append(_validate_binding_dict(stop_raw, 3))
            stop_val = 0
        elif type(stop_raw) is int and 0 <= stop_raw < 2**64:
            stop_val = stop_raw
        else:
            raise ValueError('chase_stop_addr_invalid')

        json_op.update({
            'max_hops': max_hops,
            'stop_addr': stop_raw,
            'repeat': repeat,
            'soft': soft,
            'double_read': double_read,
            'allow_unaligned': allow_unaligned,
        })

        step_bytes = []
        json_steps = []
        for si, st in enumerate(steps):
            if not isinstance(st, dict):
                raise ValueError('chase_step_invalid')
            next_off = st.get('next_off', 0xFFFFFFFF)
            ptr_mask = st.get('ptr_mask', 0xFFFFFFFFFFFFFFFF)
            ptr_shift = st.get('ptr_shift', 0)
            st_span = st.get('span')
            exp_vt = st.get('expected_vtable_rva', 0)
            bl_off = st.get('backlink_off', 0xFFFFFFFF)
            bl_mode = st.get('backlink_mode', 'none')
            bl_addr_raw = st.get('backlink_addr', 0)
            idx_scale = st.get('index_scale', 0)
            captures = st.get('captures', ())
            if (type(next_off) is not int or (next_off != 0xFFFFFFFF and not 0 <= next_off <= 65536)
                    or type(ptr_mask) is not int or not 0 <= ptr_mask < 2**64
                    or type(ptr_shift) is not int or not 0 <= ptr_shift <= 63
                    or type(st_span) is not int or not 8 <= st_span <= max_span
                    or type(exp_vt) is not int or not 0 <= exp_vt < 2**64
                    or type(bl_off) is not int or (bl_off != 0xFFFFFFFF and not 0 <= bl_off <= 65536)
                    or bl_mode not in ('none', 'prev_node', 'explicit_addr')
                    or type(idx_scale) is not int or not 0 <= idx_scale <= 255
                    or not isinstance(captures, (list, tuple)) or len(captures) > 16):
                raise ValueError('chase_step_invalid')
            if _is_bundle_binding(bl_addr_raw):
                bindings.append(_validate_binding_dict(bl_addr_raw, 4 + si))
                bl_addr_val = 0
            elif type(bl_addr_raw) is int and 0 <= bl_addr_raw < 2**64:
                bl_addr_val = bl_addr_raw
            else:
                raise ValueError('chase_backlink_addr_invalid')
            cap_pairs = []
            for pair in captures:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    raise ValueError('chase_capture_invalid')
                c_off, c_sz = pair
                if (type(c_off) is not int or type(c_sz) is not int
                        or c_off < 0 or not 1 <= c_sz <= 4096
                        or c_off + c_sz > st_span
                        or (not double_read and c_sz > 64)):
                    raise ValueError('chase_capture_invalid')
                cap_pairs.append([c_off, c_sz])
            bm_code = {'none': 0, 'prev_node': 1, 'explicit_addr': 2}[bl_mode]
            step_bytes.append(struct.pack(
                '<IQBIQIBQBH',
                next_off, ptr_mask, ptr_shift, st_span, exp_vt,
                bl_off, bm_code, bl_addr_val, idx_scale, len(cap_pairs),
            ))
            for c_off, c_sz in cap_pairs:
                step_bytes.append(struct.pack('<II', c_off, c_sz))
            json_steps.append({
                'next_off': next_off,
                'ptr_mask': ptr_mask,
                'ptr_shift': ptr_shift,
                'span': st_span,
                'expected_vtable_rva': exp_vt,
                'backlink_off': bl_off,
                'backlink_mode': bl_mode,
                'backlink_addr': bl_addr_raw,
                'index_scale': idx_scale,
                'captures': cap_pairs,
            })
        json_op['steps'] = json_steps
        flags = (FLAG_SOFT if soft else 0) | (0 if double_read else FLAG_SINGLE_READ)
        hdr = struct.pack(
            '<BQQQIHQBBH',
            0 if start_kind == 'heap' else 1,
            start_val, slot_val, owner_val, start_span,
            max_hops, stop_val,
            1 if repeat else 0,
            1 if allow_unaligned else 0,
            len(step_bytes) and len(steps),
        )
        return flags, hdr + b''.join(step_bytes), json_op, bindings

    def _normalize_chase_payload(self, p: dict) -> dict:
        hops_raw = p.get('hops')
        if type(hops_raw) is not list:
            raise ValueError('chase_hops_type')
        hops_out = []
        for h in hops_raw:
            caps_out = tuple(
                c if isinstance(c, bytes) else (bytes(c) if isinstance(c, (bytearray, memoryview)) else bytes.fromhex(c))
                for c in h['captures']
            )
            hops_out.append({
                'addr': number(h['addr']),
                'owner_slot': number(h['owner_slot']),
                'captures': caps_out,
            })
        return {
            'stop_reason': p['stop_reason'],
            'capture_window_ns': p['capture_window_ns'],
            'double_read_equal': p['double_read_equal'],
            'single_read': bool(p.get('single_read', False)),
            'torn_read_possible': bool(p.get('torn_read_possible', False)),
            'hops': tuple(hops_out),
        }

    def chase(self, spec: dict | None = None, **kwargs):
        """Follow 1..64 bounded pointer hops inside a packet."""
        if self.packet_id is None:
            raise ValueError('packet_not_started')
        merged = dict(spec or {})
        merged.update(kwargs)
        binary_active = bool(getattr(self, '_binary_active', False))
        flags, body, json_op, bindings = self._build_chase_op(merged, binary_mode=binary_active)
        if bindings:
            raise ValueError('bundle_binding_outside_bundle')
        if not merged.get('double_read', True) and not getattr(self, '_packet_fast_mode', False):
            raise ValueError('single_read_unavailable')
        if binary_active:
            p = self._exchange_binary(OP_CHASE, flags, body, 'native_pending_chase')
        else:
            line = 'chase ' + json.dumps(json_op, separators=(',', ':'))
            if len(line) > 4096:
                raise ValueError('chase_line_too_long')
            p = self._exchange(line, 'native_pending_chase')
        try:
            self._pending(p)
            return self._normalize_chase_payload(p)
        except Exception as error:
            self.connection_failed = True
            raise NativeReadError('collector_pending_chase_mismatch') from error

    def _build_walk_list_op(self, spec: dict, *, binary_mode: bool):
        if not isinstance(spec, dict):
            raise ValueError('walk_list_spec_invalid')
        max_span = self.effective_max_owner_span
        bindings = []

        def _u64_or_bind(key: str, slot: int, *, allow_zero: bool = False):
            raw = spec.get(key, 0 if allow_zero else None)
            if _is_bundle_binding(raw):
                bindings.append(_validate_binding_dict(raw, slot))
                return 0, raw
            if type(raw) is int and (0 <= raw < 2**64 if allow_zero else 0 < raw < 2**64):
                return raw, raw
            raise ValueError(f'walk_list_{key}_invalid')

        head_val, head_raw = _u64_or_bind('head_addr', 0, allow_zero=True)
        slot_val, slot_raw = _u64_or_bind('owner_slot', 1, allow_zero=False)
        owner_val, owner_raw = _u64_or_bind('expected_owner', 2, allow_zero=False)
        sentinel_val, sentinel_raw = _u64_or_bind('sentinel', 3, allow_zero=True)
        if head_val == 0 and not _is_bundle_binding(head_raw) and head_val != sentinel_val:
            raise ValueError('walk_list_head_addr_invalid')

        span = spec.get('span')
        next_off = spec.get('next_off')
        prev_off = spec.get('prev_off', 0xFFFFFFFF)
        node_read_size = spec.get('node_read_size')
        node_span = spec.get('node_span')
        max_nodes = spec.get('max_nodes', 256)
        max_total_bytes = spec.get('max_total_bytes', 262144)
        anchor_mode = spec.get('anchor_mode', 'all')
        max_allowed = 2097152 if binary_mode else 262144
        if (type(span) is not int or not 1 <= span <= max_span
                or type(node_read_size) is not int or not 8 <= node_read_size <= 4096
                or type(node_span) is not int or not node_read_size <= node_span <= max_span
                or type(next_off) is not int or next_off < 0 or next_off + 8 > node_read_size
                or type(prev_off) is not int or (prev_off != 0xFFFFFFFF and (prev_off < 0 or prev_off + 8 > node_read_size))
                or type(max_nodes) is not int or not 1 <= max_nodes <= 2048
                or type(max_total_bytes) is not int or not 1 <= max_total_bytes <= max_allowed
                or anchor_mode not in ('all', 'head_only')):
            raise ValueError('walk_list_params_invalid')

        flt = spec.get('filter')
        has_filter = flt is not None
        f_off, f_mask, f_eq, f_is_rva, f_mode_str, fm_code = 0, 0xFFFFFFFFFFFFFFFF, 0, False, 'skip', 0
        if has_filter:
            if not isinstance(flt, dict):
                raise ValueError('walk_list_filter_invalid')
            f_off = flt.get('offset')
            f_mask = flt.get('mask', 0xFFFFFFFFFFFFFFFF)
            f_eq = flt.get('eq', 0)
            f_is_rva = flt.get('is_rva', False)
            f_mode_str = flt.get('mode', 'skip')
            if (type(f_off) is not int or f_off < 0 or f_off + 8 > node_read_size
                    or type(f_mask) is not int or not 0 <= f_mask < 2**64
                    or type(f_eq) is not int or not 0 <= f_eq < 2**64
                    or type(f_is_rva) is not bool or f_mode_str not in ('skip', 'stop')):
                raise ValueError('walk_list_filter_invalid')
            fm_code = 0 if f_mode_str == 'skip' else 1

        extract_ranges = spec.get('extract_ranges', ())
        if not isinstance(extract_ranges, (list, tuple)) or len(extract_ranges) > 16:
            raise ValueError('walk_list_extract_invalid')
        ext_pairs = []
        for rg in extract_ranges:
            if not isinstance(rg, (list, tuple)) or len(rg) != 2:
                raise ValueError('walk_list_extract_invalid')
            r_off, r_sz = rg
            if type(r_off) is not int or type(r_sz) is not int or r_off < 0 or r_sz <= 0 or r_off + r_sz > node_read_size:
                raise ValueError('walk_list_extract_invalid')
            ext_pairs.append([r_off, r_sz])

        body_parts = [
            struct.pack(
                '<QQQIQIIIIIIBB',
                head_val, slot_val, owner_val, span, sentinel_val,
                next_off, prev_off, node_read_size, node_span,
                max_nodes, max_total_bytes,
                0 if anchor_mode == 'all' else 1,
                1 if has_filter else 0,
            ),
            struct.pack('<IQQBB', f_off, f_mask, f_eq, 1 if f_is_rva else 0, fm_code),
            struct.pack('<H', len(ext_pairs)),
        ]
        for r_off, r_sz in ext_pairs:
            body_parts.append(struct.pack('<II', r_off, r_sz))

        json_op = {
            'head_addr': head_raw,
            'owner_slot': slot_raw,
            'expected_owner': owner_raw,
            'span': span,
            'sentinel': sentinel_raw,
            'next_off': next_off,
            'prev_off': prev_off,
            'node_read_size': node_read_size,
            'node_span': node_span,
            'max_nodes': max_nodes,
            'max_total_bytes': max_total_bytes,
            'anchor_mode': anchor_mode,
        }
        if has_filter:
            json_op['filter'] = {
                'offset': f_off,
                'mask': f_mask,
                'eq': f_eq,
                'is_rva': f_is_rva,
                'mode': f_mode_str,
            }
        if ext_pairs:
            json_op['extract_ranges'] = ext_pairs
        return 0, b''.join(body_parts), json_op, bindings

    def _normalize_walk_list_payload(self, p: dict) -> dict:
        nodes_raw = p.get('nodes')
        if type(nodes_raw) is not list:
            raise ValueError('walk_list_nodes_type')
        nodes_out = []
        for n in nodes_raw:
            raw = _extract_bytes(n.get('bytes'), n.get('bytes_hex'))
            nodes_out.append({
                'addr': number(n['addr']),
                'owner_slot': number(n['owner_slot']),
                'next': number(n['next']),
                'bytes': raw,
            })
        return {
            'visited_count': p['visited_count'],
            'emitted_count': p['emitted_count'],
            'stop_reason': p['stop_reason'],
            'truncated': bool(p['truncated']),
            'anchor_mode': p['anchor_mode'],
            'capture_window_ns': p['capture_window_ns'],
            'double_read_equal': p['double_read_equal'],
            'nodes': tuple(nodes_out),
        }

    def walk_list(self, spec: dict | None = None, **kwargs):
        """Walk a bounded intrusive linked list inside a packet."""
        if self.packet_id is None:
            raise ValueError('packet_not_started')
        merged = dict(spec or {})
        merged.update(kwargs)
        binary_active = bool(getattr(self, '_binary_active', False))
        flags, body, json_op, bindings = self._build_walk_list_op(merged, binary_mode=binary_active)
        if bindings:
            raise ValueError('bundle_binding_outside_bundle')
        if binary_active:
            p = self._exchange_binary(OP_WALK_LIST, flags, body, 'native_pending_walk_list')
        else:
            line = 'walk_list ' + json.dumps(json_op, separators=(',', ':'))
            if len(line) > 4096:
                raise ValueError('walk_list_line_too_long')
            p = self._exchange(line, 'native_pending_walk_list')
        try:
            self._pending(p)
            return self._normalize_walk_list_payload(p)
        except Exception as error:
            self.connection_failed = True
            raise NativeReadError('collector_pending_walk_list_mismatch') from error

    def _build_bundle_sub_op(self, op_spec: dict, *, binary_mode: bool):
        if not isinstance(op_spec, dict):
            raise ValueError('bundle_op_invalid')
        op_name = op_spec.get('op')
        bindings = []
        max_read = self.effective_max_read_size
        max_span = self.effective_max_owner_span

        def _val_or_bind(raw, slot: int, *, allow_zero: bool = False):
            if _is_bundle_binding(raw):
                bindings.append(_validate_binding_dict(raw, slot))
                return 0
            if type(raw) is int and (0 <= raw < 2**64 if allow_zero else 0 < raw < 2**64):
                return raw
            raise ValueError('bundle_operand_invalid')

        if op_name in ('read', 'read_single'):
            is_single = op_name == 'read_single'
            sz = op_spec.get('size')
            sp = op_spec.get('span')
            if (type(sz) is not int or not 1 <= sz <= (64 if is_single else max_read)
                    or type(sp) is not int or not 1 <= sp <= max_span):
                raise ValueError('bundle_read_invalid')
            addr = _val_or_bind(op_spec.get('address'), 0)
            slot = _val_or_bind(op_spec.get('owner_slot'), 1)
            owner = _val_or_bind(op_spec.get('expected_owner'), 2)
            body = BIN_READ_REQ_STRUCT.pack(addr, sz, slot, owner, sp)
            return OP_READ, (FLAG_SINGLE_READ if is_single else 0), body, op_spec, bindings

        if op_name in ('read_batch', 'read_batch_soft'):
            is_soft = op_name == 'read_batch_soft'
            is_single = bool(op_spec.get('single_read', False))
            reqs = op_spec.get('requests')
            if not isinstance(reqs, (list, tuple)) or not 1 <= len(reqs) <= 64:
                raise ValueError('bundle_read_batch_invalid')
            parts = [struct.pack('<H', len(reqs))]
            total_b = 0
            for ri, req in enumerate(reqs):
                if not isinstance(req, (list, tuple)) or len(req) != 5:
                    raise ValueError('bundle_read_batch_invalid')
                sz, sp = req[1], req[4]
                if (type(sz) is not int or not 1 <= sz <= (64 if is_single else max_read)
                        or type(sp) is not int or not 1 <= sp <= max_span):
                    raise ValueError('bundle_read_batch_invalid')
                total_b += sz
                addr = _val_or_bind(req[0], ri * 3 + 0)
                slot = _val_or_bind(req[2], ri * 3 + 1)
                owner = _val_or_bind(req[3], ri * 3 + 2)
                parts.append(BIN_READ_REQ_STRUCT.pack(addr, sz, slot, owner, sp))
            if total_b > self.effective_max_batch_bytes:
                raise ValueError('bundle_read_batch_bytes_invalid')
            sub_flags = (FLAG_SOFT if is_soft else 0) | (FLAG_SINGLE_READ if is_single else 0)
            return OP_READ_BATCH, sub_flags, b''.join(parts), op_spec, bindings

        if op_name in ('module', 'module_batch'):
            if op_name == 'module':
                rva, sz = op_spec.get('rva'), op_spec.get('size')
                if type(rva) is not int or rva < 0 or type(sz) is not int or not 1 <= sz <= max_read:
                    raise ValueError('bundle_module_invalid')
                body = struct.pack('<H', 1) + BIN_MOD_REQ_STRUCT.pack(rva, sz)
                return OP_MODULE, 0, body, op_spec, bindings
            reqs = op_spec.get('requests')
            if not isinstance(reqs, (list, tuple)) or not 1 <= len(reqs) <= 64:
                raise ValueError('bundle_module_batch_invalid')
            parts = [struct.pack('<H', len(reqs))]
            total_b = 0
            for rva, sz in reqs:
                if type(rva) is not int or rva < 0 or type(sz) is not int or not 1 <= sz <= max_read:
                    raise ValueError('bundle_module_batch_invalid')
                total_b += sz
                parts.append(BIN_MOD_REQ_STRUCT.pack(rva, sz))
            if total_b > self.effective_max_batch_bytes:
                raise ValueError('bundle_module_batch_bytes_invalid')
            return OP_MODULE, FLAG_BATCH, b''.join(parts), op_spec, bindings

        if op_name in ('object', 'object_batch'):
            is_batch = op_name == 'object_batch'
            is_soft = bool(op_spec.get('soft', False))
            if is_batch:
                reqs = op_spec.get('requests')
                if not isinstance(reqs, (list, tuple)) or not 1 <= len(reqs) <= 64:
                    raise ValueError('bundle_object_batch_invalid')
            else:
                reqs = [(op_spec.get('address'), op_spec.get('vtable_rva'), op_spec.get('fields'))]
            parts = [struct.pack('<H', len(reqs))]
            total_flds = 0
            for oi, (addr_raw, vt_rva, flds) in enumerate(reqs):
                addr = _val_or_bind(addr_raw, oi)
                if type(vt_rva) is not int or vt_rva < 0 or not isinstance(flds, (list, tuple)) or not 1 <= len(flds) <= 64:
                    raise ValueError('bundle_object_invalid')
                total_flds += len(flds)
                parts.append(struct.pack('<QQH', addr, vt_rva, len(flds)))
                for off, sz in flds:
                    if type(off) is not int or off < 0 or type(sz) is not int or not 1 <= sz <= 4096:
                        raise ValueError('bundle_object_invalid')
                    parts.append(struct.pack('<II', off, sz))
            if total_flds > 64:
                raise ValueError('bundle_object_fields_invalid')
            sub_flags = (FLAG_BATCH if is_batch else 0) | (FLAG_SOFT if is_soft else 0)
            return OP_OBJECT_BATCH, sub_flags, b''.join(parts), op_spec, bindings

        if op_name == 'chase':
            sub_flags, sub_body, json_op, ch_binds = self._build_chase_op(op_spec, binary_mode=binary_mode)
            json_with_op = {'op': 'chase', **json_op}
            return OP_CHASE, sub_flags, sub_body, json_with_op, ch_binds

        if op_name == 'walk_list':
            sub_flags, sub_body, json_op, wl_binds = self._build_walk_list_op(op_spec, binary_mode=binary_mode)
            json_with_op = {'op': 'walk_list', **json_op}
            return OP_WALK_LIST, sub_flags, sub_body, json_with_op, wl_binds

        raise ValueError(f'bundle_unknown_op:{op_name}')

    def _normalize_bundle_result(self, entry: dict) -> dict:
        if 'kind' in entry and 'payload' in entry:
            kind = entry['kind']
            sp = entry['payload']
            if kind == 'native_pending_sample':
                return {**sp, 'op': 'read_single' if sp.get('single_read') else 'read'}
            if kind == 'native_pending_batch_sample':
                out = {k: v for k, v in sp.items() if k != 'items_bytes'}
                out['op'] = 'read_batch'
                out['items'] = tuple(sp['items_bytes'])
                return out
            if kind == 'native_pending_batch_soft_sample':
                return {**sp, 'op': 'read_batch_soft', 'items': tuple(sp['items'])}
            if kind == 'native_pending_module_sample':
                return {**sp, 'op': 'module'}
            if kind == 'native_pending_module_batch_sample':
                out = {k: v for k, v in sp.items() if k != 'items_bytes'}
                out['op'] = 'module_batch'
                out['items'] = tuple(sp['items_bytes'])
                return out
            if kind == 'native_pending_object_snapshot':
                fmap = {
                    (number(f['offset']), f['size']): _extract_bytes(f.get('first_bytes'), f.get('first_hex'))
                    for f in sp['fields']
                }
                return {
                    'op': 'object',
                    'object_address': number(sp['object_address']),
                    'vtable_rva': number(sp['vtable_rva']),
                    'fields': fmap,
                    'capture_window_ns': sp.get('capture_window_ns', 0),
                }
            if kind == 'native_pending_object_batch':
                out_items = []
                for it in sp['items']:
                    if not it['ok']:
                        out_items.append((False, it['error']))
                    else:
                        fmap = {
                            (number(f['offset']), f['size']): _extract_bytes(f.get('first_bytes'), f.get('first_hex'))
                            for f in it['fields']
                        }
                        out_items.append((True, fmap))
                return {
                    'op': 'object_batch',
                    'soft': bool(sp['soft']),
                    'items': tuple(out_items),
                    'capture_window_ns': sp.get('capture_window_ns', 0),
                }
            if kind == 'native_pending_chase':
                return {'op': 'chase', **self._normalize_chase_payload(sp)}
            if kind == 'native_pending_walk_list':
                return {'op': 'walk_list', **self._normalize_walk_list_payload(sp)}
            return entry

        op = entry.get('op')
        if op in ('read', 'read_single'):
            return {
                **{k: v for k, v in entry.items() if k != 'bytes_hex'},
                'bytes': _extract_bytes(entry.get('bytes'), entry.get('bytes_hex')),
            }
        if op == 'read_batch':
            return {
                **entry,
                'items': tuple(bytes.fromhex(x) for x in entry['items']),
            }
        if op == 'read_batch_soft':
            items = tuple(
                (True, bytes.fromhex(it['bytes_hex'])) if it['ok'] else (False, it['error'])
                for it in entry['items']
            )
            return {**entry, 'items': items}
        if op == 'module':
            return {
                **{k: v for k, v in entry.items() if k != 'bytes_hex'},
                'bytes': _extract_bytes(entry.get('bytes'), entry.get('bytes_hex')),
            }
        if op == 'module_batch':
            return {**entry, 'items': tuple(bytes.fromhex(x) for x in entry['items'])}
        if op == 'object':
            fmap = {
                (number(f['offset']), f['size']): _extract_bytes(f.get('first_bytes'), f.get('first_hex'))
                for f in entry['fields']
            }
            return {
                'op': 'object',
                'object_address': number(entry['object_address']),
                'vtable_rva': number(entry['vtable_rva']),
                'fields': fmap,
                'capture_window_ns': entry.get('capture_window_ns', 0),
            }
        if op == 'object_batch':
            out_items = []
            for it in entry['items']:
                if not it['ok']:
                    out_items.append((False, it['error']))
                else:
                    fmap = {
                        (number(f['offset']), f['size']): _extract_bytes(f.get('first_bytes'), f.get('first_hex'))
                        for f in it['fields']
                    }
                    out_items.append((True, fmap))
            return {
                'op': 'object_batch',
                'soft': bool(entry['soft']),
                'items': tuple(out_items),
                'capture_window_ns': entry.get('capture_window_ns', 0),
            }
        if op == 'chase':
            return {'op': 'chase', **self._normalize_chase_payload(entry)}
        if op == 'walk_list':
            return {'op': 'walk_list', **self._normalize_walk_list_payload(entry)}
        return entry

    def bundle(self, max_commands: int, max_elapsed_ms: int, ops, *, fast: bool = False):
        """Execute a complete begin + ops + end_retry packet in one collector round-trip."""
        if self.packet_id is not None:
            raise ValueError('packet_already_active')
        if (type(max_commands) is not int or not 1 <= max_commands <= 12000
                or type(max_elapsed_ms) is not int or not 1 <= max_elapsed_ms <= 300000
                or type(fast) is not bool
                or not isinstance(ops, (list, tuple)) or not 1 <= len(ops) <= 128):
            raise ValueError('bundle_invalid')
        use_fast = fast and self.supports_fast_packet
        binary_active = bool(getattr(self, '_binary_active', False))
        built = [self._build_bundle_sub_op(op_spec, binary_mode=binary_active) for op_spec in ops]
        has_bindings = any(b[4] for b in built)

        if binary_active:
            parts = [struct.pack('<IIH', max_commands, max_elapsed_ms, len(built))]
            for sub_op, sub_flags, sub_body, _json_op, bindings in built:
                parts.append(struct.pack('<HHH', sub_op, sub_flags, len(bindings)))
                for slot, ref_op, ref_item, byte_off, add_s in bindings:
                    parts.append(struct.pack('<HHHIq', slot, ref_op, ref_item, byte_off, add_s))
                parts.append(struct.pack('<I', len(sub_body)))
                parts.append(sub_body)
            hdr_flags = (FLAG_FAST if use_fast else 0) | (FLAG_HAS_VAR_BINDINGS if has_bindings else 0)
            p = self._exchange_binary(
                OP_BUNDLE,
                hdr_flags,
                b''.join(parts),
                'native_bundle_finished',
                allow_bundle_discard=True,
            )
        else:
            payload_obj = {
                'max_commands': max_commands,
                'max_elapsed_ms': max_elapsed_ms,
                'fast': use_fast,
                'ops': [b[3] for b in built],
            }
            line = 'bundle ' + json.dumps(payload_obj, separators=(',', ':'))
            if len(line) > 4096:
                raise ValueError('bundle_line_too_long')
            p = self._exchange(line, 'native_bundle_finished', allow_bundle_discard=True)

        expected_mapping = 'packet_rpm_anchors_fast_v1' if use_fast else 'packet_observed_pages_initial_ranges_and_end_v3'
        if (not self._identity_matches(p) or p.get('packet_id') != self.command_id or p.get('validated') is not True
                or p.get('pending') is not False or p.get('commands') != len(built)
                or p.get('mapping_validation') != expected_mapping
                or p.get('anchor_validation') != 'per_request_and_end'
                or p.get('identity_and_file_verified_at_end') is not True
                or p.get('atomic_snapshot') is not False or p.get('aba_excluded') is not False
                or type(p.get('results')) is not list or len(p['results']) != len(built)):
            self.connection_failed = True
            raise NativeReadError('collector_bundle_end_mismatch')
        p = dict(p)
        p['results'] = tuple(self._normalize_bundle_result(item) for item in p['results'])
        return p


class WatchReads(PacketReads):
    """Deduplicate first-pass requests; always issue every final comparison."""

    def read(self, *key):
        if self.phase == 'discovery' and key in self.saved:
            return self.saved[key]
        return super().read(*key)

