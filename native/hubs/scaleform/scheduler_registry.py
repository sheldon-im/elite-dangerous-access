"""Read one build-locked UI scheduler registration; no process or VM calls.

Both callbacks must be uncached reads from the SAME identity-pinned native
packet. ``module_read(rva, size)`` authenticates the main image only. Heap reads
still require their real pointer slot: module G+0x38 -> groups -> pairs -> record
-> vector -> handle. A module address is never invented as a heap owner.

Static evidence (runtime/plans/active-activity-owner):
* GLOBAL_REGISTRY_RECIPE.md; ui-component-lifecycle/disassembly.txt:
  0x47346a2..0x47346e2 registers C+0x80 with G and descriptor K.
* task-fast-lookup/disassembly.txt, 0x7ee460: signed group IDs, 40-byte
  rows, then unsigned descriptor pointers in 16-byte pairs.
* task-lookup-record/disassembly.txt, 0x7e9c5b..0x7e9c86: record links,
  pending/dispatch QWORD vector capacity/count/pointer and DWORD locks.
* task-dispatch-consumer/disassembly.txt, 0x7ee7c0 and 0x7ea1a0:
  state 2 pending handles become state 1 dispatch handles; these are distinct.
* descriptor-initializers/disassembly.txt, 0x147ed0, and
  task-descriptor-layout/disassembly.txt, 0x4707b30: K-8 contains the
  callback vptr; K itself is not that vptr. Callback reads U at handle+0xd0.
* task-callback-dispatch/disassembly.txt, 0x7e80b0: null vector entries
  are valid holes. Membership is NOT an observation of an executed callback.

Supported observations have unlocked state 1 or 2 handles. Bit 31 is preserved
without a semantic name. Writer-marked locks and other states are unknown and
raise UISchedulerRegistryError. The reader never acquires the game's locks.
Fast-lookup/dispatch locks may have low-28 reader counts; pending/slow-registry
locks are accepted only at zero (the observed writers use 0 -> 0xf0000000).

Every dependency is reread before returning; every callback is bounded before
AND after return. A caller must still recheck its enclosing C owner chain,
native packet end and coordinator. Endpoint equality excludes neither ABA nor
changes between reads. Only the selected group/descriptor record is followed;
other handle pointers in that record are diagnostics, not typed components or
an enumeration of globally active UI objects. Product eligibility stays false.
"""
from __future__ import annotations

import math
import struct
import time
from typing import Callable

from native.hubs.scaleform.constants import resolve_scaleform_profile

REGISTRY_LOCKS_SIZE = 8  # byte length of every profile's registry_locks_request
MAX_GROUPS, MAX_PAIRS, MAX_VECTOR = 64, 128, 128
MAX_USER_ADDRESS = 0x00007FFFFFFFFFFF
Reader = Callable[[int, int, int, int, int], bytes]
ModuleReader = Callable[[int, int], bytes]


class UISchedulerRegistryError(ValueError):
    pass


def _fail(reason):
    raise UISchedulerRegistryError('ui_scheduler_registry_' + reason)


def _integer(value):
    return type(value) is int


def _pointer(value, label, *, nullable=False):
    if not _integer(value) or value < 0 or value > MAX_USER_ADDRESS or value & 7 or (not nullable and not value):
        _fail(label + '_pointer_invalid')
    return value


def _range(address, size, label):
    if (not _integer(address) or not _integer(size) or address <= 0 or size < 1 or
            address > MAX_USER_ADDRESS or size > MAX_USER_ADDRESS - address + 1):
        _fail(label + '_range_invalid')


def _q(raw, offset=0):
    return struct.unpack_from('<Q', raw, offset)[0]


def _handle(value):
    group_raw = value >> 32
    return {'raw': hex(value), 'group_id_raw': group_raw,
            'group_id': group_raw - (1 << 32) if group_raw & (1 << 31) else group_raw,
            'state_raw': (value >> 1) & 7, 'index': (value >> 4) & 0x7ffffff,
            'update_lock_raw': value & 1, 'bit31_raw': (value >> 31) & 1}


def _lock(value, label, *, readers_allowed):
    if value & 0xf0000000 or (not readers_allowed and value != 0):
        _fail(label + '_lock_busy_or_unverified')
    return {'raw': value, 'high4_raw': value >> 28, 'low28_raw': value & 0xfffffff,
            'writer_marker_observed': False, 'lock_acquired_by_reader': False}


def _same_unlocked_registry_locks(previous, current):
    """Only the fast lookup's low 28 reader bits may differ at an endpoint."""
    for raw in (previous, current):
        if type(raw) is not bytes or len(raw) != REGISTRY_LOCKS_SIZE:
            return False
        fast, slow = struct.unpack('<2I', raw)
        if fast & 0xf0000000 or slow != 0:
            return False
    return True


class _Reads:
    def __init__(self, read, module_read, base, max_reads, max_seconds, *, image_size):
        self.read, self.module_read, self.base = read, module_read, base
        self.image_size = image_size
        self.max_reads, self.max_seconds = max_reads, max_seconds
        self.started, self.count = time.monotonic(), 0
        self.dependencies, self.bytes_seen = {}, {}

    def deadline(self):
        if time.monotonic() - self.started > self.max_seconds:
            _fail('deadline_exceeded')

    def call(self, kind, args):
        self.deadline()
        if self.count >= self.max_reads:
            _fail('read_budget_exceeded')
        self.count += 1
        result = (self.module_read if kind == 'module' else self.read)(*args)
        self.deadline()
        if not isinstance(result, (bytes, bytearray, memoryview)):
            _fail('read_result_not_bytes')
        raw = bytes(result)
        if len(raw) != args[1]:
            _fail('short_read')
        key = (kind, args)
        if key in self.dependencies and self.dependencies[key] != raw:
            _fail('dependency_changed')
        address = self.base + args[0] if kind == 'module' else args[0]
        for i, byte in enumerate(raw):
            if self.bytes_seen.get(address + i, byte) != byte:
                _fail('overlapping_dependency_changed')
            self.bytes_seen[address + i] = byte
        self.dependencies[key] = raw
        return raw

    def module(self, rva, size):
        if not _integer(rva) or not _integer(size) or rva < 0 or not 1 <= size <= 4096 or rva + size > self.image_size:
            _fail('module_range_invalid')
        return self.call('module', (rva, size))

    def heap(self, address, size, owner_slot, owner, span):
        _pointer(owner_slot, 'owner_slot')
        _pointer(owner, 'owner')
        _range(address, size, 'read')
        _range(owner, span, 'owner')
        if size > 4096 or span > 1048576 or address < owner or address + size > owner + span:
            _fail('read_outside_owner')
        if self.base <= address < self.base + self.image_size:
            _fail('module_bytes_require_module_reader')
        return self.call('read', (address, size, owner_slot, owner, span))

    def recheck(self):
        # Revisit descendant pointers before their owners, then root module data.
        # This is an endpoint check, not an atomic snapshot or acquired lock.
        dependencies = list(self.dependencies)
        for kind, args in reversed(dependencies):
            self.call(kind, args)
        self.deadline()


def read_ui_scheduler_registry(read: Reader, module_read: ModuleReader, *,
                               build_id: str, module_base: int,
                               component: int, component_owner_slot: int,
                               max_reads: int = 1024, max_seconds: float = 3) -> dict:
    """Return one pending-packet registration proof or raise on any ambiguity.

    ``component_owner_slot`` must currently store the exact complete C pointer.
    The caller owns the higher path to this slot. State 2 returns pending-only,
    never dispatch eligibility. No cache, process, function or input is invoked.
    Callback failures propagate; malformed/unsupported values raise the error
    type above. The count includes this helper's complete dependency recheck.
    """
    profile = resolve_scaleform_profile(build_id)
    if profile is None:
        _fail('unsupported_build')
    _pointer(module_base, 'module_base')
    if module_base & 0xffff or module_base + profile.image_size - 1 > MAX_USER_ADDRESS:
        _fail('module_base_invalid')
    _pointer(component, 'component')
    _pointer(component_owner_slot, 'component_owner_slot')
    if (not _integer(max_reads) or not 1 <= max_reads <= 1024 or
            type(max_seconds) not in (int, float) or not math.isfinite(max_seconds) or not 0 < max_seconds <= 3):
        _fail('limits_invalid')
    if not callable(read) or not callable(module_read):
        _fail('reader_not_callable')
    io = _Reads(read, module_read, module_base, max_reads, max_seconds, image_size=profile.image_size)
    c, c_slot, c_span = component, component_owner_slot, 0x158
    for offset, expected in profile.component_vtables.items():
        if _q(io.heap(c + offset, 8, c_slot, c, c_span)) != module_base + expected:
            _fail('component_vtable_mismatch')
    manager = _pointer(_q(io.heap(c + 0x150, 8, c_slot, c, c_span)), 'manager')
    if _q(io.heap(manager, 8, c + 0x150, manager, 0x798)) != module_base + profile.manager_vtable_rva:
        _fail('manager_vtable_mismatch')
    if (_q(io.heap(manager + 0x760, 8, c + 0x150, manager, 0x798)) != c or
            _q(io.heap(manager + 0x790, 8, c + 0x150, manager, 0x798)) != c + 0x58):
        _fail('manager_component_backlink_mismatch')
    handle_address = c + 0x80
    handle_raw = _q(io.heap(handle_address, 8, c_slot, c, c_span))
    handle = _handle(handle_raw)
    if handle['update_lock_raw'] or handle['state_raw'] not in (1, 2):
        _fail('current_handle_state_busy_or_unsupported')

    g, descriptor = module_base + profile.registry_rva, module_base + profile.descriptor_rva
    if (_q(io.module(profile.descriptor_rva - 8, 8)) != module_base + profile.descriptor_vtable_rva or
            _q(io.module(profile.descriptor_vtable_rva, 8)) != module_base + profile.callback_rva):
        _fail('descriptor_callback_type_mismatch')
    group_count, group_array = struct.unpack('<2Q', io.module(profile.registry_rva + 0x30, 16))
    fast_lock, slow_lock = struct.unpack('<2I', io.module(*profile.registry_locks_request))
    locks = {'registry_fast': _lock(fast_lock, 'registry_fast', readers_allowed=True),
             'registry_slow': _lock(slow_lock, 'registry_slow', readers_allowed=False)}
    if not 1 <= group_count <= MAX_GROUPS:
        _fail('group_count_outside_supported_bounds')
    _pointer(group_array, 'group_array')
    group_bytes = io.heap(group_array, group_count * 40, g + 0x38, group_array, group_count * 40)
    groups, used_arrays = [], set()
    for index in range(group_count):
        raw = group_bytes[index * 40:(index + 1) * 40]
        group_id = struct.unpack_from('<i', raw)[0]
        pair_count, pair_array = struct.unpack_from('<2Q', raw, 0x18)
        if groups and group_id <= groups[-1]['group_id']:
            _fail('groups_not_strictly_signed_sorted')
        if pair_count > MAX_PAIRS:
            _fail('pair_count_outside_supported_bounds')
        _pointer(pair_array, 'pair_array', nullable=not pair_count)
        if pair_count:
            if pair_array in used_arrays:
                _fail('group_pair_array_duplicated')
            used_arrays.add(pair_array)
            _range(pair_array, pair_count * 16, 'pair_array')
        groups.append({'group_id': group_id, 'row_address': group_array + index * 40,
                       'pair_count': pair_count, 'pair_array': pair_array})
    matches = [row for row in groups if row['group_id'] == handle['group_id']]
    if len(matches) != 1 or not matches[0]['pair_count']:
        _fail('current_group_not_registered_in_fast_table')
    group = matches[0]
    pair_array, pair_count = group['pair_array'], group['pair_count']
    pair_bytes = io.heap(pair_array, pair_count * 16, group['row_address'] + 0x20,
                         pair_array, pair_count * 16)
    pairs, seen_records = [], set()
    for index in range(pair_count):
        key, record = struct.unpack_from('<2Q', pair_bytes, index * 16)
        _pointer(key, 'descriptor')
        _pointer(record, 'record')
        if pairs and key <= pairs[-1]['descriptor']:
            _fail('pairs_not_strictly_unsigned_sorted')
        if record in seen_records:
            _fail('record_pointer_duplicated')
        seen_records.add(record)
        pairs.append({'descriptor': key, 'record': record, 'owner_slot': pair_array + index * 16 + 8})
    matches = [pair for pair in pairs if pair['descriptor'] == descriptor]
    if len(matches) != 1:
        _fail('current_descriptor_not_in_group')
    pair = matches[0]
    record, record_slot = pair['record'], pair['owner_slot']
    # +0 is not needed by the proven relationship and is not assigned a meaning.
    record_bytes = io.heap(record + 4, 0x4c, record_slot, record, 0x50)
    if (struct.unpack_from('<i', record_bytes)[0] != handle['group_id'] or
            _q(record_bytes, 4) != descriptor or _q(record_bytes, 12) != g + 0x68):
        _fail('record_group_descriptor_registry_mismatch')
    pending_lock, dispatch_lock = struct.unpack_from('<2I', record_bytes, 0x44)
    locks.update(pending=_lock(pending_lock, 'pending', readers_allowed=False),
                 dispatch=_lock(dispatch_lock, 'dispatch', readers_allowed=True))

    vectors, handles_seen = {}, set()
    for name, offset, state in (('pending', 0x18, 2), ('dispatch', 0x30, 1)):
        capacity, count, pointer = struct.unpack_from('<3Q', record_bytes, offset - 4)
        if not 0 <= count <= capacity <= MAX_VECTOR:
            _fail(name + '_vector_bounds_invalid')
        _pointer(pointer, name + '_vector', nullable=capacity == 0)
        if capacity == 0 and pointer:
            _fail(name + '_zero_capacity_with_pointer')
        if capacity:
            _range(pointer, capacity * 8, name + '_vector_capacity')
        raw = io.heap(pointer, count * 8, record + offset + 16, pointer, count * 8) if count else b''
        entries = []
        for index in range(count):
            address = _q(raw, index * 8)
            if not address:
                entries.append({'index': index, 'handle_address': None, 'state': 'null_hole'})
                continue
            _pointer(address, name + '_handle')
            if address in handles_seen:
                _fail('handle_duplicated_within_or_across_vectors')
            handles_seen.add(address)
            slot = pointer + index * 8
            value = _q(io.heap(address, 8, slot, address, 8))
            decoded = _handle(value)
            if (decoded['update_lock_raw'] or decoded['state_raw'] != state or
                    decoded['index'] != index or decoded['group_id'] != handle['group_id']):
                _fail(name + '_handle_state_group_or_index_mismatch')
            entries.append({'index': index, 'handle_address': hex(address), 'owner_slot': hex(slot),
                            'handle': decoded, 'is_current_component': address == handle_address,
                            'other_component_type_verified': False})
        vectors[name] = {'capacity': capacity, 'count': count, 'address': hex(pointer),
                         'owner_slot': hex(record + offset + 16), 'entries': entries}
    registration = 'dispatch' if handle['state_raw'] == 1 else 'pending'
    vector = vectors[registration]
    index = handle['index']
    if (index >= vector['count'] or vector['entries'][index]['handle_address'] != hex(handle_address) or
            vector['entries'][index]['handle']['raw'] != handle['raw']):
        _fail('current_handle_not_at_encoded_vector_index')
    dependency_count = len(io.dependencies)
    io.recheck()
    io.deadline()
    result = {
        'schema': 1, 'kind': 'ui_scheduler_registry_candidate', 'build_id': profile.build_id,
        'status': 'pending_packet_validation', 'source': 'native_research',
        'component': hex(c), 'component_owner_slot': hex(c_slot), 'manager': hex(manager),
        'component_type_and_manager_backlinks_verified': True,
        'handle_address': hex(handle_address), 'handle': handle,
        'registration_state': registration, 'registration_membership_verified': True,
        'dispatch_membership_verified': registration == 'dispatch',
        'registry_rva': hex(profile.registry_rva), 'descriptor_rva': hex(profile.descriptor_rva),
        'callback_rva': hex(profile.callback_rva), 'group_count': group_count,
        'group_ids': [row['group_id'] for row in groups],
        'selected_group_row': hex(group['row_address']), 'pair_count': pair_count,
        'record': hex(record), 'record_owner_slot': hex(record_slot),
        'record_fields_hex': record_bytes.hex(), 'locks': locks, 'vectors': vectors,
        'enumeration_scope': 'selected_group_and_ui_descriptor_record_only',
        'other_groups_pair_tables_read': False, 'all_global_ui_callbacks_enumerated': False,
        'other_handle_component_types_verified': False,
        'callback_execution_observed': False, 'global_uniqueness_verified': False,
        'active_input_owner_verified': False, 'modal_order_verified': False,
        'product_eligible': False, 'object_lifetime': 'unproven', 'generation': None,
        'atomic_snapshot': False, 'aba_excluded': False,
        'dependency_recheck': {'scope': 'all_helper_module_and_anchored_heap_reads',
                              'unique_dependencies': dependency_count, 'complete': True,
                              'uncached_callbacks_required': True, 'game_locks_acquired': False},
        'caller_owner_chain_recheck_required': True, 'caller_native_end_required': True,
        'caller_coordinator_recheck_required': True,
        'read_count': io.count,
    }
    elapsed = time.monotonic() - io.started
    if elapsed > max_seconds:
        _fail('deadline_exceeded_at_return')
    result['elapsed_seconds'] = elapsed
    return result
