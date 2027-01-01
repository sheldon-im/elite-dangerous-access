"""Build-specific, address-free UI scheduler discovery using bounded reads.

No process, VM, callback or input is invoked. The two readers must provide
uncached reads from ONE identity-pinned native packet. This helper visits every
observed group and looks up only the exact UI descriptor. A dispatch entry is
followed through real pointer owners: vector slot -> H -> [H+0xd0]=U ->
[U+0x760]=C. C=H-0x80 is never used as a fabricated heap owner.

Static evidence under runtime/plans/active-activity-owner:
* task-callback-dispatch/disassembly.txt, 0x7e80e1..0x7e8104 loads a non-null
  dispatch handle and supplies it as RDX to the descriptor's callback.
* task-descriptor-layout/disassembly.txt, 0x4707b37..0x4707b4d reads U at
  [RDX+0xd0]. descriptor-initializers verifies K-8, not K, is the callback.
* ui-manager-ctor-and-order/disassembly.txt, 0x44e82d0 stores C at U+0x760;
  resource-ctor-links/candidate-disassembly.txt, 0x44ebc06..0x44ebc0d consumes
  that value as C and its +0x58 service interface. U+0x790 is checked too.
* ui-component-lifecycle/disassembly.txt, 0x47346c0..0x47346ca registers
  C+0x80; current exact C/U types and both backlinks are required below.

The underlying registry module documents group, record, vector and lock
layouts. A state-2 pending handle is diagnostic only. State-1 membership is
not callback execution, input ownership, modal order or global uniqueness.
Every dependency is reread; native end and coordinator validation remain the
caller's responsibility. Any failure raises and yields no partial candidate.
"""
from __future__ import annotations

import math
import struct
import time

from native.hubs.scaleform.scheduler_registry import (
    MAX_GROUPS, MAX_PAIRS, MAX_USER_ADDRESS, MAX_VECTOR,
    ModuleReader, Reader, UISchedulerRegistryError, _Reads, _handle,
    _integer, _lock, _pointer, _q, _range, resolve_scaleform_profile,
)

MAX_READS = 4096
MAX_COMPONENTS = 128


class UISchedulerDiscoveryError(UISchedulerRegistryError):
    pass


def _fail(reason):
    raise UISchedulerDiscoveryError('ui_scheduler_discovery_' + reason)


def _component(io, base, handle_address, handle_slot, handle, group, record, *,
               manager_vtable_rva, component_vtables):
    # Only reads at or AFTER the anchored H pointer are allowed here.
    manager_slot = handle_address + 0xd0
    manager = _pointer(_q(io.heap(manager_slot, 8, handle_slot,
                                  handle_address, 0xd8)), 'manager')
    manager_span = 0x798
    if _q(io.heap(manager, 8, manager_slot, manager, manager_span)) != base + manager_vtable_rva:
        _fail('manager_vtable_mismatch')
    component_slot = manager + 0x760
    component = _pointer(_q(io.heap(component_slot, 8, manager_slot,
                                    manager, manager_span)), 'component')
    # This is a relationship comparison, never an owner for a backward read.
    if component + 0x80 != handle_address:
        _fail('component_handle_address_mismatch')
    for offset, expected in component_vtables.items():
        if _q(io.heap(component + offset, 8, component_slot, component, 0x158)) != base + expected:
            _fail('component_vtable_mismatch')
    if (_q(io.heap(component + 0x150, 8, component_slot, component, 0x158)) != manager or
            _q(io.heap(manager + 0x790, 8, manager_slot, manager, manager_span)) != component + 0x58):
        _fail('manager_component_backlink_mismatch')
    if _q(io.heap(component + 0x80, 8, component_slot, component, 0x158)) != int(handle['raw'], 16):
        _fail('component_handle_changed')
    return {
        'component': hex(component), 'component_owner_slot': hex(component_slot),
        'manager': hex(manager), 'manager_owner_slot': hex(manager_slot),
        'handle_address': hex(handle_address), 'handle_owner_slot': hex(handle_slot),
        'handle': handle, 'registration_state': 'dispatch',
        'group_id': group['group_id'], 'group_row': hex(group['row']),
        'record': record['record'], 'record_owner_slot': record['record_owner_slot'],
        'vector_index': handle['index'], 'component_type_and_manager_backlinks_verified': True,
        'dispatch_membership_verified': True, 'callback_execution_observed': False,
        'active_input_owner_verified': False, 'modal_order_verified': False,
        'global_uniqueness_verified': False, 'product_eligible': False,
        'object_lifetime': 'unproven', 'generation': None,
    }


def read_ui_scheduler_components(read: Reader, module_read: ModuleReader, *,
                                 build_id: str, module_base: int,
                                 max_reads: int = MAX_READS,
                                 max_seconds: float = 3.0,
                                 recheck: bool = True) -> dict:
    """Return provisional components with real owner slots; no seed address.

    Missing UI descriptors or empty dispatch vectors yield an empty list, not
    a guessed component. An empty/uninitialized top-level group table remains
    unsupported. Pending handles are validated but are never followed to C/U.
    Callback failures propagate. Shared registry validation may raise
    UISchedulerRegistryError; discovery-specific failures use its subclass.
    A successful result is still pending native end/coordinator validation.
    """
    profile = resolve_scaleform_profile(build_id)
    if profile is None:
        _fail('unsupported_build')
    _pointer(module_base, 'module_base')
    if module_base & 0xffff or module_base + profile.image_size - 1 > MAX_USER_ADDRESS:
        _fail('module_base_invalid')
    if (not _integer(max_reads) or not 1 <= max_reads <= MAX_READS or
            type(max_seconds) not in (int, float) or not math.isfinite(max_seconds) or
            not 0 < max_seconds <= 3 or type(recheck) is not bool):
        _fail('limits_invalid')
    if not callable(read) or not callable(module_read):
        _fail('reader_not_callable')
    io = _Reads(read, module_read, module_base, max_reads, max_seconds, image_size=profile.image_size)
    g, descriptor = module_base + profile.registry_rva, module_base + profile.descriptor_rva
    if (_q(io.module(profile.descriptor_rva - 8, 8)) != module_base + profile.descriptor_vtable_rva or
            _q(io.module(profile.descriptor_vtable_rva, 8)) != module_base + profile.callback_rva):
        _fail('descriptor_callback_type_mismatch')
    group_count, group_array = struct.unpack('<2Q', io.module(profile.registry_rva + 0x30, 16))
    fast, slow = struct.unpack('<2I', io.module(*profile.registry_locks_request))
    locks = {'registry_fast': _lock(fast, 'registry_fast', readers_allowed=True),
             'registry_slow': _lock(slow, 'registry_slow', readers_allowed=False)}
    if not 1 <= group_count <= MAX_GROUPS:
        _fail('group_count_outside_supported_bounds')
    _pointer(group_array, 'group_array')
    raw_groups = io.heap(group_array, group_count * 40, g + 0x38,
                         group_array, group_count * 40)
    groups, seen_arrays = [], set()
    for index in range(group_count):
        offset = index * 40
        group_id = struct.unpack_from('<i', raw_groups, offset)[0]
        count, array = struct.unpack_from('<2Q', raw_groups, offset + 0x18)
        if groups and group_id <= groups[-1]['group_id']:
            _fail('groups_not_strictly_signed_sorted')
        if count > MAX_PAIRS:
            _fail('pair_count_outside_supported_bounds')
        _pointer(array, 'pair_array', nullable=not count)
        if count:
            if array in seen_arrays:
                _fail('group_pair_array_duplicated')
            seen_arrays.add(array)
            _range(array, count * 16, 'pair_array')
        groups.append({'group_id': group_id, 'row': group_array + offset,
                       'pair_count': count, 'pair_array': array})

    records, components, handles_seen, components_seen, managers_seen = [], [], set(), set(), set()
    for group in groups:
        count, array = group['pair_count'], group['pair_array']
        raw = io.heap(array, count * 16, group['row'] + 0x20, array, count * 16) if count else b''
        selected, previous_key, seen_records = None, None, set()
        for index in range(count):
            key, record = struct.unpack_from('<2Q', raw, index * 16)
            _pointer(key, 'descriptor'); _pointer(record, 'record')
            if previous_key is not None and key <= previous_key:
                _fail('pairs_not_strictly_unsigned_sorted')
            if record in seen_records:
                _fail('record_pointer_duplicated')
            seen_records.add(record); previous_key = key
            if key == descriptor:
                selected = (record, array + index * 16 + 8)
        if selected is None:
            continue
        record, record_slot = selected
        if any(row['record'] == hex(record) for row in records):
            _fail('ui_record_duplicated_across_groups')
        record_raw = io.heap(record + 4, 0x4c, record_slot, record, 0x50)
        if (struct.unpack_from('<i', record_raw)[0] != group['group_id'] or
                _q(record_raw, 4) != descriptor or _q(record_raw, 12) != g + 0x68):
            _fail('record_group_descriptor_registry_mismatch')
        pending_lock, dispatch_lock = struct.unpack_from('<2I', record_raw, 0x44)
        row = {'group_id': group['group_id'], 'record': hex(record),
               'record_owner_slot': hex(record_slot),
               'locks': {'pending': _lock(pending_lock, 'pending', readers_allowed=False),
                         'dispatch': _lock(dispatch_lock, 'dispatch', readers_allowed=True)},
               'vectors': {}}
        records.append(row)
        for name, offset, expected_state in (('pending', 0x18, 2), ('dispatch', 0x30, 1)):
            capacity, count, pointer = struct.unpack_from('<3Q', record_raw, offset - 4)
            if not 0 <= count <= capacity <= MAX_VECTOR:
                _fail(name + '_vector_bounds_invalid')
            _pointer(pointer, name + '_vector', nullable=capacity == 0)
            if capacity == 0 and pointer:
                _fail(name + '_zero_capacity_with_pointer')
            if capacity:
                _range(pointer, capacity * 8, name + '_vector_capacity')
            vector_slot = record + offset + 16
            vector_raw = io.heap(pointer, count * 8, vector_slot, pointer, count * 8) if count else b''
            entries = []
            row['vectors'][name] = {'capacity': capacity, 'count': count,
                                    'address': hex(pointer), 'owner_slot': hex(vector_slot),
                                    'entries': entries}
            for index in range(count):
                address = _q(vector_raw, index * 8)
                if not address:
                    entries.append({'index': index, 'handle_address': None, 'state': 'null_hole'})
                    continue
                _pointer(address, name + '_handle')
                if address in handles_seen:
                    _fail('handle_duplicated_within_or_across_groups_or_vectors')
                handles_seen.add(address)
                slot = pointer + index * 8
                handle = _handle(_q(io.heap(address, 8, slot, address, 8)))
                if (handle['update_lock_raw'] or handle['state_raw'] != expected_state or
                        handle['index'] != index or handle['group_id'] != group['group_id']):
                    _fail(name + '_handle_state_group_or_index_mismatch')
                entry = {'index': index, 'handle_address': hex(address),
                         'owner_slot': hex(slot), 'handle': handle,
                         'component_type_verified': False}
                entries.append(entry)
                if name == 'pending':
                    continue
                if len(components) >= MAX_COMPONENTS:
                    _fail('component_count_exceeded')
                component = _component(
                    io, module_base, address, slot, handle, group, row,
                    manager_vtable_rva=profile.manager_vtable_rva,
                    component_vtables=profile.component_vtables,
                )
                if component['component'] in components_seen or component['manager'] in managers_seen:
                    _fail('component_or_manager_duplicated')
                components_seen.add(component['component']); managers_seen.add(component['manager'])
                components.append(component); entry['component_type_verified'] = True

    dependency_count = len(io.dependencies)
    if recheck:
        io.recheck()
    io.deadline()
    result = {
        'schema': 1, 'kind': 'ui_scheduler_components_candidate',
        'source': 'native_research', 'build_id': profile.build_id,
        'module_base': hex(module_base), 'status': 'pending_packet_validation',
        'registry_rva': hex(profile.registry_rva), 'descriptor_rva': hex(profile.descriptor_rva),
        'callback_rva': hex(profile.callback_rva), 'group_count': group_count,
        'group_ids': [group['group_id'] for group in groups],
        'groups': [{'group_id': group['group_id'], 'row_address': hex(group['row']),
                    'pair_count': group['pair_count'], 'pair_array': hex(group['pair_array'])}
                   for group in groups],
        'locks': locks, 'records': records, 'components': components,
        'component_count': len(components),
        'enumeration_scope': 'all_observed_registry_groups_exact_ui_descriptor_dispatch',
        'all_group_pair_tables_read': True, 'all_global_ui_callbacks_enumerated': False,
        'pending_handles_followed_to_components': False,
        'callback_execution_observed': False, 'global_uniqueness_verified': False,
        'active_input_owner_verified': False, 'input_delivery_verified': False,
        'modal_order_verified': False, 'product_eligible': False,
        'object_lifetime': 'unproven', 'generation': None,
        'atomic_snapshot': False, 'aba_excluded': False,
        'dependency_recheck': {'scope': 'all_helper_module_and_anchored_heap_reads',
                              'unique_dependencies': dependency_count, 'complete': recheck,
                              'uncached_callbacks_required': True, 'game_locks_acquired': False},
        'caller_same_process_build_packet_required': True,
        'caller_owner_chain_recheck_required': True, 'caller_native_end_required': True,
        'caller_coordinator_recheck_required': True, 'read_count': io.count,
    }
    elapsed = time.monotonic() - io.started
    if elapsed > max_seconds:
        _fail('deadline_exceeded_at_return')
    result['elapsed_seconds'] = elapsed
    return result
