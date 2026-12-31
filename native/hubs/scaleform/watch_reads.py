"""Scaleform-aware packet reader enforcing ABC namespace and UI scheduler lock rules."""
from __future__ import annotations

from functools import partial
import struct
import time

from elite_access.native_client import NativeReadError
from native.collector.batching import (
    pack_module_batch_groups,
    pack_read_batch_groups,
    resolve_batch_limits,
)
from native.collector.module_watch import _validate_module_request
from native.collector.packet_session import WatchReads
from .constants import resolve_scaleform_profile
from .scheduler_registry import _same_unlocked_registry_locks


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
        profile = resolve_scaleform_profile(getattr(self.session, 'build_id', None))
        if (self.phase not in ('current_enabled_contract', 'home_enabled_enrollment') or
                profile is None or type(self.session.packet_id) is not int or
                self.session.packet_id <= 0 or self.session.packet_id != self.module_packet_id or
                size != 16 or owner != table or span != 16 or
                self.saved.get((file, 8, file_slot, file, 0x148)) !=
                    struct.pack('<Q', self.session.module_base + profile.focus_domain_vt['file']) or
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
        profile = resolve_scaleform_profile(getattr(self.session, 'build_id', None))
        locks_request = profile.registry_locks_request if profile is not None else None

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
            if self.phase == 'registry_collection' and locks_request is not None and key == locks_request:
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
            if self.phase == 'registry_collection' and locks_request is not None and key == locks_request:
                self._registry_locks_collected = True
            return raw
        return self.call('module', [rva, size], checked)

    def _registry_end_locks_match(self, key, previous, current):
        profile = resolve_scaleform_profile(getattr(self.session, 'build_id', None))
        if (not self._registry_locks_collected or self.phase != 'end_recheck' or profile is None or
                key != profile.registry_locks_request or not _same_unlocked_registry_locks(previous, current)):
            return False
        rva, size = key
        return not any((start, length) != key and start < rva + size and rva < start + length
                       for start, length in self.modules)

    def _pack_read_batch(self, keys, offset):
        max_items, max_bytes, max_chars = resolve_batch_limits(self.session)
        groups = pack_read_batch_groups(
            keys[offset:offset + max_items],
            max_items=max_items,
            max_batch_bytes=max_bytes,
            max_line_chars=max_chars,
        )
        return groups[0] if groups else ()

    def _pack_module_batch(self, keys, offset):
        max_items, max_bytes, max_chars = resolve_batch_limits(self.session)
        groups = pack_module_batch_groups(
            keys[offset:offset + max_items],
            max_items=max_items,
            max_batch_bytes=max_bytes,
            max_line_chars=max_chars,
        )
        return groups[0] if groups else ()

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

    def recheck(self, *, _registered_ui_scheduler=False):
        # Both sides of the heap recheck use uncached module reads. This is an
        # endpoint consistency check; an unchanged ABA remains unproved.
        self.phase = 'end_recheck'
        module_read = self.module_read
        if _registered_ui_scheduler is True:
            module_read = partial(module_read, _registry_end_read=True)
        for key in self._abc_namespace_minimum:
            self._check_namespace_count_scope(key)
        self._recheck_group('module', tuple(self.modules), module_read)
        super().recheck()
        self._recheck_group('module', tuple(self.modules), module_read)
