"""Main-image reads in the same bounded packet as owned heap observations.

An image mapping proves the address belongs to the verified executable, not
that it owns a heap object. Pointer traversal still uses the actual stored
pointer slot. No process write, input, VM call, or product enrollment exists.
"""
from __future__ import annotations
from functools import partial
import struct
import time

from native.focus_manager_domain import VT
from native.menu_watch_probe import BatchWatchSession, WatchReads, number
from native.ui_scheduler_registry import BUILD_ID, REGISTRY_LOCKS_REQUEST, _same_unlocked_registry_locks
from elite_access.native_client import NativeReadError


def _validate_module_request(session, rva, size):
    if getattr(session, 'closed', False) is True or getattr(session, 'connection_failed', False) is True:
        raise NativeReadError('module_collector_closed_or_failed')
    child = getattr(session, 'child', None)
    if child is not None and child.poll() is not None:
        raise NativeReadError('module_collector_not_running')
    raw_max = getattr(session, 'effective_max_read_size', 4096)
    max_read = raw_max if (type(raw_max) is int and 1 <= raw_max <= 65536) else 4096
    if (type(session.packet_id) is not int or session.packet_id <= 0 or
            type(session.module_size) is not int or type(rva) is not int or type(size) is not int or
            not 0 <= rva < session.module_size or not 1 <= size <= max_read or
            size > session.module_size - rva):
        raise ValueError('module_packet_read_invalid')


class ModuleWatchSession(BatchWatchSession):
    def _next(self):
        result = super()._next()
        if result.get('kind') == 'native_identity':
            self.module_identity = result['payload']
        if result.get('kind') == 'native_server_ready':
            self.module_greeting = result['payload']
        return result

    def __enter__(self):
        try:
            super().__enter__()
            identity = self.module_identity
            self.module_size = identity.get('module_size')
            if (type(self.module_size) is not int or not 4096 <= self.module_size <= 1 << 30 or
                    type(self.module_base) is not int or self.module_base <= 0 or self.module_base % 65536 or
                    self.module_base + self.module_size >= 1 << 47 or
                    identity.get('identity_scope') != 'disk_file_and_remote_pe_headers' or
                    self.module_greeting.get('module_packet_reads') is not True):
                raise NativeReadError('module_packet_capability_or_identity_unverified')
            return self
        except Exception:
            self.close()
            raise

    def _module_line(self, rva, size):
        _validate_module_request(self, rva, size)
        return f'module {rva} {size}'

    def pipeline_reads(self, requests):
        def object_line(address, vtable, fields):
            normalized = tuple((number(offset), number(size)) for offset, size in fields)
            return self._object_line(address, vtable, normalized)

        encoders = {'module': self._module_line, 'read': self._read_line, 'object': object_line}
        if not 1 <= len(requests) <= self.max_pipeline_reads:
            raise ValueError('collector_pipeline_size_invalid')
        return self._pipeline(tuple(encoders[kind](*args) for kind, args in requests))

    def module_batch(self, requests):
        """Read 1..64 bounded main-image ranges in a single packet command."""
        if not requests or len(requests) > self.max_read_batch_items:
            raise ValueError('module_batch_size_invalid')
        tokens = []
        total_bytes = 0
        for rva, size in requests:
            _validate_module_request(self, rva, size)
            tokens.append(f'{rva:#x}:{size}')
            total_bytes += size
        if total_bytes > self.effective_max_batch_bytes:
            raise ValueError('module_batch_bytes_invalid')
        line = 'module_batch ' + ' '.join(tokens)
        if len(line) > self.max_read_batch_line_chars:
            raise ValueError('module_batch_line_too_long')
        payload = self._exchange(line, 'native_pending_module_batch_sample')
        try:
            self._pending(payload)
            items = payload.get('items')
            if (number(payload.get('module_base', 0)) != self.module_base or
                    payload.get('module_size') != self.module_size or
                    payload.get('count') != len(requests) or type(items) is not list or len(items) != len(requests) or
                    payload.get('double_read_equal') is not True or
                    payload.get('owner_anchor_checked') is not False or
                    payload.get('main_image_mapping_verified') is not True or
                    payload.get('atomic_snapshot') is not False or
                    payload.get('product_eligible') is not False or
                    payload.get('aba_excluded') is not False or
                    payload.get('object_lifetime') != 'unproven' or
                    payload.get('runtime_semantics') is not None):
                raise ValueError('module_batch_sample_shape')
            out = []
            for (_rva, size), hex_str in zip(requests, items):
                if type(hex_str) is not str:
                    raise ValueError('module_batch_item_type')
                raw = bytes.fromhex(hex_str)
                if len(raw) != size:
                    raise ValueError('module_batch_item_size')
                out.append(raw)
            return tuple(out)
        except (KeyError, TypeError, ValueError, NativeReadError) as error:
            self.connection_failed = True
            raise NativeReadError('collector_pending_module_batch_sample_mismatch') from error

    def module_read(self, rva, size):
        payload = self._exchange(self._module_line(rva, size), 'native_pending_module_sample')
        try:
            self._pending(payload)
            if (number(payload.get('module_base', 0)) != self.module_base or
                    payload.get('module_size') != self.module_size or
                    number(payload.get('rva', -1)) != rva or
                    number(payload.get('address', 0)) != self.module_base + rva or
                    payload.get('size') != size or payload.get('double_read_equal') is not True or
                    payload.get('owner_anchor_checked') is not False or
                    payload.get('main_image_mapping_verified') is not True or
                    payload.get('atomic_snapshot') is not False or
                    payload.get('product_eligible') is not False or
                    payload.get('aba_excluded') is not False or
                    payload.get('object_lifetime') != 'unproven' or
                    payload.get('runtime_semantics') is not None or
                    'owner_address' in payload or 'expected_owner' in payload):
                raise ValueError('module_sample_shape')
            raw = bytes.fromhex(payload['bytes_hex'])
            if len(raw) != size:
                raise ValueError('module_sample_size')
            return raw
        except (KeyError, TypeError, ValueError, NativeReadError) as error:
            self.connection_failed = True
            raise NativeReadError('collector_pending_module_sample_mismatch') from error


class ModuleWatchReads(WatchReads):
    def __init__(self, session, limits, emit=lambda item: None):
        super().__init__(session, limits, emit)
        self.modules = {}
        self.module_packet_id = None
        self._registry_locks_collected = False
        self.registry_reader_count_changes = 0
        self.snapshot_read_counts = None
        self._abc_namespace_minimum = {}
        self._batch_read_queue = None
        self._batch_module_queue = None

    @staticmethod
    def _namespace_count_intersects(key, start, size):
        address = key[0]
        return start < address + 8 and address < start + size

    def _namespace_count_overlap(self, key, other):
        address, size, slot, _owner, _span = other
        return (other != key and self._namespace_count_intersects(key, address, size) or
                self._namespace_count_intersects(key, slot, 8))

    def _check_namespace_count_scope(self, key):
        if (any(self._namespace_count_overlap(key, other) for other in self.saved) or
                any(self._namespace_count_intersects(key, address + offset, size)
                    for address, _vtable, fields in self.objects
                    for offset, size in ((0, 8), *fields)) or
                any(self._namespace_count_intersects(key, self.session.module_base + rva, size)
                    for rva, size in self.modules)):
            raise ValueError('abc_namespace_count_exact_overlap')

    def _abc_namespace_count(self, key, file_slot):
        """Sample a typed ABCFile namespace header, preserving the first raw value."""
        table, size, owner_slot, owner, span = key
        file = owner_slot - 0x38
        if (self.phase not in ('current_enabled_contract', 'home_enabled_enrollment') or
                self.session.build_id != BUILD_ID or type(self.session.packet_id) is not int or
                self.session.packet_id <= 0 or self.session.packet_id != self.module_packet_id or
                size != 16 or owner != table or span != 16 or
                self.saved.get((file, 8, file_slot, file, 0x148)) !=
                    struct.pack('<Q', self.session.module_base + VT['file']) or
                self.saved.get((owner_slot, 8, file_slot, file, 0x148)) != struct.pack('<Q', table)):
            raise ValueError('abc_namespace_count_owner_unverified')
        self._check_namespace_count_scope(key)

        def checked():
            current = self.session.read(*key)
            original = self.saved.get(key, current)
            used = self._check_namespace_count(key, original, current, self._abc_namespace_minimum.get(key, 1))
            self.saved.setdefault(key, original)
            # Keep the literal first sample available for the cold proof and replay.
            return original, used

        return self.call('read', list(key), checked)

    def _confirm_abc_namespace_count(self, key, minimum, current_used):
        # Every entry on the successful lookup path contributed to the proof.
        # Unrelated entries can change occupancy while that path stays stable.
        original_used, = struct.unpack_from('<Q', self.saved[key])
        if not 1 <= minimum <= min(original_used, current_used):
            raise ValueError('abc_namespace_count_below_walked_chain')
        self._abc_namespace_minimum[key] = max(minimum, self._abc_namespace_minimum.get(key, 0))

    @staticmethod
    def _check_namespace_count(key, original, current, minimum):
        if type(original) is bytes and len(original) == 16 and type(current) is bytes and len(current) == 16:
            old_used, old_mask = struct.unpack('<2Q', original)
            used, mask = struct.unpack('<2Q', current)
            if (old_mask == mask < 8192 and not ((mask + 1) & mask) and
                    minimum <= old_used <= mask + 1 and minimum <= used <= mask + 1):
                return used
        raise ValueError(f'packet_value_changed:{hex(key[0])}:{key[1]}')

    def read(self, *key):
        if self._abc_namespace_minimum:
            if any(self._namespace_count_overlap(header, key) for header in self._abc_namespace_minimum):
                raise ValueError('abc_namespace_count_exact_overlap')
            minimum = self._abc_namespace_minimum.get(key)
            if minimum is not None and self.phase == 'end_recheck':
                original = self.saved[key]
                self._recheck_abc_namespace_count(key, original, minimum)
                return original
        return super().read(*key)

    def _recheck_abc_namespace_count(self, key, original, minimum):
        self.call('read', list(key), lambda: self._check_namespace_count(key, original, self.session.read(*key),
                                                                       minimum))

    def module_read(self, rva, size, *, _registry_end_read=False):
        # Python bools compare equal to integer dictionary keys. Validate even
        # cache hits, and never let an old packet or expired scope reuse bytes.
        _validate_module_request(self.session, rva, size)
        if self.module_packet_id is None:
            self.module_packet_id = self.session.packet_id
        if self.module_packet_id != self.session.packet_id:
            raise ValueError('module_read_cache_packet_changed')
        elapsed = time.monotonic() - self.started
        if elapsed < 0 or elapsed >= self.limits.max_seconds:
            raise ValueError('module_read_deadline_exceeded')
        key = (rva, size)
        if self.phase == 'discovery' and key in self.modules:
            return self.modules[key]

        if self._batch_module_queue:
            queued_key, raw = self._batch_module_queue.pop(0)
            if queued_key != key:
                raise ValueError('batch_module_queue_key_mismatch')
            if not isinstance(raw, bytes) or len(raw) != size:
                raise ValueError('module_short_or_nonbytes_read')
            reader_count_changed = False
            for previous_key, previous in self.modules.items():
                start, length = previous_key
                left, right = max(start, rva), min(start + length, rva + size)
                if left < right and raw[left - rva:right - rva] != previous[left - start:right - start]:
                    if (_registry_end_read is not True or previous_key != key or
                            not self._registry_end_locks_match(key, previous, raw)):
                        raise ValueError('module_packet_value_changed')
                    reader_count_changed = True
            if reader_count_changed:
                self.registry_reader_count_changes += 1
            else:
                self.modules[key] = raw
            if self.phase == 'registry_collection' and key == REGISTRY_LOCKS_REQUEST:
                self._registry_locks_collected = True
            return raw

        def checked():
            raw = self.session.module_read(*key)
            if not isinstance(raw, bytes) or len(raw) != size:
                raise ValueError('module_short_or_nonbytes_read')
            reader_count_changed = False
            for previous_key, previous in self.modules.items():
                start, length = previous_key
                left, right = max(start, rva), min(start + length, rva + size)
                if left < right and raw[left-rva:right-rva] != previous[left-start:right-start]:
                    if (_registry_end_read is not True or previous_key != key or
                            not self._registry_end_locks_match(key, previous, raw)):
                        raise ValueError('module_packet_value_changed')
                    reader_count_changed = True
            if reader_count_changed:
                # Keep the original cold sample for subsequent exact consumers.
                self.registry_reader_count_changes += 1
            else:
                self.modules[key] = raw
            if self.phase == 'registry_collection' and key == REGISTRY_LOCKS_REQUEST:
                self._registry_locks_collected = True
            return raw
        return self.call('module', [rva, size], checked)

    def _registry_end_locks_match(self, key, previous, current):
        if (not self._registry_locks_collected or self.phase != 'end_recheck' or self.session.build_id != BUILD_ID or
                key != REGISTRY_LOCKS_REQUEST or not _same_unlocked_registry_locks(previous, current)):
            return False
        rva, size = key
        return not any((start, length) != key and start < rva + size and rva < start + length
                       for start, length in self.modules)

    def _pack_read_batch(self, keys, offset):
        max_items = min(getattr(self.session, 'max_read_batch_items', 64), 64)
        max_bytes = getattr(self.session, 'effective_max_batch_bytes', 32768)
        max_chars = getattr(self.session, 'max_read_batch_line_chars', 3960)
        group = []
        total_bytes = 0
        line_chars = len('read_batch')
        idx = offset
        while idx < len(keys) and len(group) < max_items:
            key = keys[idx]
            item_bytes = key[1]
            # Conservative upper bound for hex token + space
            token_len = 1 + len(f'{key[0]:#x}:{item_bytes}:{key[2]:#x}:{key[3]:#x}:{key[4]:#x}')
            if group and (total_bytes + item_bytes > max_bytes or line_chars + token_len > max_chars):
                break
            group.append(key)
            total_bytes += item_bytes
            line_chars += token_len
            idx += 1
        return tuple(group)

    def _pack_module_batch(self, keys, offset):
        max_items = min(getattr(self.session, 'max_read_batch_items', 64), 64)
        max_bytes = getattr(self.session, 'effective_max_batch_bytes', 32768)
        max_chars = getattr(self.session, 'max_read_batch_line_chars', 3960)
        group = []
        total_bytes = 0
        line_chars = len('module_batch')
        idx = offset
        while idx < len(keys) and len(group) < max_items:
            rva, size = keys[idx]
            token_len = 1 + len(f'{rva:#x}:{size}')
            if group and (total_bytes + size > max_bytes or line_chars + token_len > max_chars):
                break
            group.append((rva, size))
            total_bytes += size
            line_chars += token_len
            idx += 1
        return tuple(group)

    def batch_heap_recheck(self, keys, checked, remaining, deadline, *, _allow_read_batch=True):
        """Pipeline or read_batch already-known heap reads, preserving each caller check."""
        if self.phase == 'discovery':
            raise ValueError('heap_recheck_discovery_cache_forbidden')
        if (_allow_read_batch and getattr(self.session, 'supports_read_batch', False) is True
                and callable(getattr(self.session, 'read_batch', None))
                and not self._abc_namespace_minimum and self._batch_read_queue is None):
            offset = 0
            while offset < len(keys):
                deadline()
                group = self._pack_read_batch(keys, offset)
                if (len(group) < 2 or remaining() < 1 or
                        self.limits.max_requests - self.count < 1 or
                        time.monotonic() - self.started >= self.limits.max_seconds):
                    checked(keys[offset])
                    offset += 1
                    continue
                raws = self.call('read_batch', [len(group)], lambda g=group: self.session.read_batch(g))
                self._batch_read_queue = list(zip(group, raws))
                try:
                    for key in group:
                        checked(key)
                    if self._batch_read_queue:
                        raise ValueError('batch_read_queue_unconsumed')
                finally:
                    self._batch_read_queue = None
                offset += len(group)
            return
        pipeline = getattr(self.session, 'pipeline_reads', None)
        window = getattr(self.session, 'max_pipeline_reads', 0)
        if not callable(pipeline) or type(window) is not int or window < 2:
            for key in keys:
                checked(key)
            return
        offset = 0
        while offset < len(keys):
            deadline()
            size = min(window, 128, len(keys) - offset)
            if (size < 2 or remaining() < size or
                    self.limits.max_requests - self.count < size or
                    time.monotonic() - self.started >= self.limits.max_seconds):
                checked(keys[offset])
                offset += 1
                continue
            group = keys[offset:offset + size]
            with pipeline(tuple(('read', key) for key in group)) as dispatched:
                if dispatched:
                    self.emit({'event': 'dispatched', 'kind': 'pipeline', 'phase': self.phase,
                               'first_command_id_expected': self.session.command_id + 1,
                               'request_count': size})
                for key in group:
                    checked(key)
            offset += size

    def batch_module_recheck(self, keys, checked, remaining, deadline):
        """Pipeline or module_batch already-known module reads, preserving each caller check."""
        if self.phase == 'discovery':
            raise ValueError('module_recheck_discovery_cache_forbidden')
        if (getattr(self.session, 'supports_read_batch', False) is True
                and callable(getattr(self.session, 'module_batch', None))
                and self._batch_module_queue is None):
            offset = 0
            while offset < len(keys):
                deadline()
                group = self._pack_module_batch(keys, offset)
                if (len(group) < 2 or remaining() < 1 or
                        self.limits.max_requests - self.count < 1 or
                        time.monotonic() - self.started >= self.limits.max_seconds):
                    checked(keys[offset])
                    offset += 1
                    continue
                raws = self.call('module_batch', [len(group)], lambda g=group: self.session.module_batch(g))
                self._batch_module_queue = list(zip(group, raws))
                try:
                    for key in group:
                        checked(key)
                    if self._batch_module_queue:
                        raise ValueError('batch_module_queue_unconsumed')
                finally:
                    self._batch_module_queue = None
                offset += len(group)
            return
        pipeline = getattr(self.session, 'pipeline_reads', None)
        window = getattr(self.session, 'max_pipeline_reads', 0)
        if not callable(pipeline) or type(window) is not int or window < 2:
            for key in keys:
                checked(key)
            return
        offset = 0
        while offset < len(keys):
            deadline()
            size = min(window, 128, len(keys) - offset)
            if (size < 2 or remaining() < size or
                    self.limits.max_requests - self.count < size or
                    time.monotonic() - self.started >= self.limits.max_seconds):
                checked(keys[offset])
                offset += 1
                continue
            group = keys[offset:offset + size]
            with pipeline(tuple(('module', key) for key in group)) as dispatched:
                if dispatched:
                    self.emit({'event': 'dispatched', 'kind': 'pipeline', 'phase': self.phase,
                               'first_command_id_expected': self.session.command_id + 1,
                               'request_count': size})
                for key in group:
                    checked(key)
            offset += size

    def read_heap_values(self, keys, *, guard, read=None):
        """Read known ranges in order, finishing a sent batch on byte mismatch."""
        use_batch = read is None
        read = self.read if read is None else read
        values = []
        mismatch = None

        def collect(key):
            nonlocal mismatch
            try:
                values.append(read(*key))
            except ValueError as error:
                # This comparison error is raised after a full native reply.
                # All other failures keep the transport's ordinary handling.
                if str(error) != f'packet_value_changed:{hex(key[0])}:{key[1]}':
                    raise
                if mismatch is None:
                    mismatch = error

        def before_window():
            guard()
            if mismatch is not None:
                raise mismatch

        before_window()
        self.batch_heap_recheck(keys, collect, lambda: self.limits.max_requests - self.count, before_window,
                                _allow_read_batch=use_batch)
        before_window()
        return tuple(values)

    def _recheck_group(self, kind, keys, read):
        """Use read_batch / module_batch for eligible rechecks on batch-capable collectors."""
        if (kind == 'read' and read == self.read and self.phase != 'discovery'
                and getattr(self.session, 'supports_read_batch', False) is True
                and not self._abc_namespace_minimum and self._batch_read_queue is None):
            self.batch_heap_recheck(
                tuple(keys), lambda key: read(*key),
                lambda: self.limits.max_requests - self.count, lambda: None,
            )
            return
        is_mod_read = (read == self.module_read
                       or (isinstance(read, partial) and read.func == self.module_read))
        if (kind == 'module' and is_mod_read and self.phase != 'discovery'
                and getattr(self.session, 'supports_read_batch', False) is True
                and self._batch_module_queue is None):
            self.batch_module_recheck(
                tuple(keys), lambda key: read(*key),
                lambda: self.limits.max_requests - self.count, lambda: None,
            )
            return
        super()._recheck_group(kind, keys, read)

    def recheck(self, *, _registered_ui_scheduler=False, _owned_snapshot=False):
        # Both sides of the heap recheck use uncached module reads. This is an
        # endpoint consistency check; an unchanged ABA remains unproved.
        self.phase = 'end_recheck'
        module_read = self.module_read
        if _registered_ui_scheduler is True:
            module_read = partial(module_read, _registry_end_read=True)
        for key in self._abc_namespace_minimum:
            self._check_namespace_count_scope(key)
        self._recheck_group('module', tuple(self.modules), module_read)
        if _owned_snapshot:
            from native.current_ui_snapshot import OwnedReadSnapshot

            def read(key, expected):
                minimum = self._abc_namespace_minimum.get(key)
                if minimum is not None:
                    self._recheck_abc_namespace_count(key, expected, minimum)
                    return

                def checked():
                    if self.session.read(*key) != expected:
                        raise ValueError(f'ui_snapshot_owned_bytes_changed:{key[0]:#x}:{key[1]}')

                self.call('read', list(key), checked)

            snapshot = OwnedReadSnapshot.from_reads(self.saved)
            if not self._abc_namespace_minimum.keys() <= {key for key, _ in snapshot.blocks}:
                raise ValueError('abc_namespace_count_snapshot_missing')
            self.snapshot_read_counts = {'original': len(self.saved), 'compacted': len(snapshot.blocks)}
            self.phase = 'snapshot_end_recheck'
            snapshot.recheck(read, lambda keys, compare: self._recheck_group('read', keys, compare))
            self.phase = 'end_recheck'
            self._recheck_group('object', tuple(self.objects), self.object_fields)
        else:
            super().recheck()
        self._recheck_group('module', tuple(self.modules), module_read)
