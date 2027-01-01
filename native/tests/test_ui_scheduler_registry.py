"""Synthetic bytes and callbacks only; no game, collector or process access."""
import struct
import unittest
from unittest.mock import patch

from native.hubs.scaleform import constants as sc
from native.hubs.scaleform import scheduler_registry as module
from native.hubs.scaleform.scheduler_registry import UISchedulerRegistryError, read_ui_scheduler_registry


class Memory:
    def __init__(self, *, base=0x180000000, shift=0, group=7, state=1):
        self.base, self.memory, self.calls, self.counts = base, {}, [], {}
        self.before_call, self.after_call = None, None
        self.component, self.manager, self.owner = 0x2300000 + shift, 0x2400000 + shift, 0x10000 + shift
        self.groups, self.pairs, self.record = 0x3000000 + shift, 0x3100000 + shift, 0x3200000 + shift
        self.pending, self.dispatch = 0x3300000 + shift, 0x3400000 + shift
        self.other_pending, self.other_dispatch = 0x3500000 + shift, 0x3600000 + shift
        self.group, self.state = group, state
        self.g, self.k = base + sc.REGISTRY_RVA, base + sc.DESCRIPTOR_RVA
        self.write(self.component, bytes(0x158)); self.write(self.manager, bytes(0x798))
        self.pack(self.owner, '<Q', self.component)
        for offset, vt in sc.COMPONENT_VTABLES.items():
            self.pack(self.component + offset, '<Q', base + vt)
        self.pack(self.component + 0x150, '<Q', self.manager)
        self.pack(self.manager, '<Q', base + sc.MANAGER_VTABLE_RVA)
        self.pack(self.manager + 0x760, '<Q', self.component)
        self.pack(self.manager + 0x790, '<Q', self.component + 0x58)
        self.pack(self.k - 8, '<Q', base + sc.DESCRIPTOR_VTABLE_RVA)
        # This is a neighboring descriptor, deliberately NOT the callback vptr.
        self.pack(self.k, '<Q', base + 0x56032a0)
        self.pack(base + sc.DESCRIPTOR_VTABLE_RVA, '<Q', base + sc.CALLBACK_RVA)
        self.pack(self.g + 0x30, '<2Q', 3, self.groups)
        self.pack(self.g + 0x60, '<2I', 0, 0)
        self.write(self.groups, bytes(3 * 40))
        for i, value in enumerate((-2, group, 12)):
            self.pack(self.groups + i * 40, '<i', value)
        self.pack(self.groups + 40 + 0x18, '<2Q', 3, self.pairs)
        for i, key in enumerate((self.k - 16, self.k, self.k + 16)):
            self.pack(self.pairs + i * 16, '<2Q', key, self.record if i == 1 else self.record + 0x100 * (i + 1))
        self.write(self.record, bytes(0x50))
        self.pack(self.record + 4, '<i2Q', group, self.k, self.g + 0x68)
        if state == 1:
            self.pending_handles = [self.other_pending]
            self.dispatch_handles = [self.other_dispatch, self.component + 0x80, 0]
        else:
            self.pending_handles = [self.other_pending, self.component + 0x80, 0]
            self.dispatch_handles = [self.other_dispatch]
        self.set_vector('pending', self.pending_handles)
        self.set_vector('dispatch', self.dispatch_handles)

    def write(self, address, raw):
        self.memory.update((address + i, byte) for i, byte in enumerate(raw))

    def pack(self, address, fmt, *values):
        self.write(address, struct.pack(fmt, *values))

    def get(self, address, size):
        return bytes(self.memory[address + i] for i in range(size))

    def q(self, address):
        return int.from_bytes(self.get(address, 8), 'little')

    def handle(self, state, index, *, group=None, bit31=0, lock=0):
        group = self.group if group is None else group
        return ((group & 0xffffffff) << 32) | (bit31 << 31) | (index << 4) | (state << 1) | lock

    def set_vector(self, name, handles):
        pointer, offset, state = ((self.pending, 0x18, 2) if name == 'pending' else (self.dispatch, 0x30, 1))
        self.pack(self.record + offset, '<3Q', len(handles), len(handles), pointer if handles else 0)
        self.write(pointer, b''.join(struct.pack('<Q', x) for x in handles))
        for i, address in enumerate(handles):
            if address:
                self.pack(address, '<Q', self.handle(state, i))

    def invoke(self, kind, args, action):
        key = (kind, args)
        self.calls.append(key); self.counts[key] = self.counts.get(key, 0) + 1
        if self.before_call:
            self.before_call(self, key)
        result = action()
        if self.after_call:
            result = self.after_call(self, key, result)
        return result

    def read(self, address, size, owner_slot, owner, span):
        def action():
            assert not self.base <= address < self.base + sc.IMAGE_SIZE
            if self.q(owner_slot) != owner:
                raise ValueError('fixture_owner_changed')
            assert owner <= address and address + size <= owner + span
            return self.get(address, size)
        return self.invoke('read', (address, size, owner_slot, owner, span), action)

    def module_read(self, rva, size):
        assert 0 <= rva and 0 < size <= 4096 and rva + size <= sc.IMAGE_SIZE
        return self.invoke('module', (rva, size), lambda: self.get(self.base + rva, size))

    def run(self, **kwargs):
        return read_ui_scheduler_registry(self.read, self.module_read,
            build_id=sc.BUILD_ID, module_base=self.base, component=self.component,
            component_owner_slot=self.owner, **kwargs)


class UISchedulerRegistryTests(unittest.TestCase):
    def test_dispatch_registration_uses_real_owner_chain_and_full_recheck(self):
        m = Memory(); result = m.run()
        self.assertEqual(result['registration_state'], 'dispatch')
        self.assertTrue(result['dispatch_membership_verified'])
        self.assertEqual(result['handle_address'], hex(m.component + 0x80))
        self.assertEqual(result['handle']['index'], 1)
        self.assertEqual(result['vectors']['dispatch']['entries'][2]['state'], 'null_hole')
        self.assertEqual(set(m.counts.values()), {2})
        self.assertEqual(result['read_count'], result['dependency_recheck']['unique_dependencies'] * 2)
        self.assertIn(('read', (m.groups, 120, m.g + 0x38, m.groups, 120)), m.calls)
        self.assertIn(('read', (m.pairs, 48, m.groups + 40 + 0x20, m.pairs, 48)), m.calls)
        self.assertIn(('read', (m.record + 4, 0x4c, m.pairs + 24, m.record, 0x50)), m.calls)
        self.assertIn(('read', (m.component + 0x80, 8, m.dispatch + 8, m.component + 0x80, 8)), m.calls)
        for field in ('product_eligible', 'atomic_snapshot', 'aba_excluded', 'callback_execution_observed',
                      'global_uniqueness_verified', 'active_input_owner_verified', 'modal_order_verified',
                      'all_global_ui_callbacks_enumerated', 'other_handle_component_types_verified'):
            self.assertFalse(result[field])
        self.assertIsNone(result['generation'])
        self.assertEqual(result['status'], 'pending_packet_validation')

    def test_pending_is_not_dispatch_and_sparse_holes_are_supported(self):
        m = Memory(state=2); result = m.run()
        self.assertEqual(result['registration_state'], 'pending')
        self.assertTrue(result['registration_membership_verified'])
        self.assertFalse(result['dispatch_membership_verified'])
        self.assertEqual(result['vectors']['pending']['entries'][2]['state'], 'null_hole')

    def test_signed_group_order_and_relocated_module_and_heap(self):
        for base, shift in ((0x7ff600000000, 0x100000000), (0x200000000, 0x7000000)):
            m = Memory(base=base, shift=shift, group=-1)
            result = m.run()
            self.assertEqual(result['group_ids'], [-2, -1, 12])
            self.assertEqual(result['handle']['group_id_raw'], 0xffffffff)
            self.assertEqual(result['component'], hex(m.component))

    def test_bit31_is_preserved_without_guessing_its_semantics(self):
        m = Memory(); m.pack(m.component + 0x80, '<Q', m.handle(1, 1, bit31=1))
        self.assertEqual(m.run()['handle']['bit31_raw'], 1)

    def test_current_component_types_manager_and_backlinks_are_required(self):
        for field in ('vt0', 'vt8', 'vt58', 'manager_vt', 'manager', 'back_c', 'back_interface', 'owner'):
            m = Memory()
            address = {'vt0': m.component, 'vt8': m.component + 8, 'vt58': m.component + 0x58,
                       'manager_vt': m.manager, 'manager': m.component + 0x150,
                       'back_c': m.manager + 0x760, 'back_interface': m.manager + 0x790, 'owner': m.owner}[field]
            m.pack(address, '<Q', 0)
            with self.subTest(field=field), self.assertRaises(ValueError):
                m.run()

    def test_descriptor_key_is_not_the_callback_vptr_slot(self):
        for address_kind in ('object_vptr', 'first_function'):
            m = Memory()
            address = m.k - 8 if address_kind == 'object_vptr' else m.base + sc.DESCRIPTOR_VTABLE_RVA
            m.pack(address, '<Q', m.q(m.k))
            with self.subTest(field=address_kind), self.assertRaisesRegex(UISchedulerRegistryError, 'descriptor_callback_type_mismatch'):
                m.run()

    def test_group_count_order_and_missing_group_are_rejected(self):
        for kind in ('empty', 'large', 'duplicate', 'unsigned_order', 'missing'):
            m = Memory()
            if kind in ('empty', 'large'):
                m.pack(m.g + 0x30, '<Q', 0 if kind == 'empty' else 65)
            else:
                ids = {'duplicate': [-2, 7, 7], 'unsigned_order': [7, 12, -2], 'missing': [-2, 6, 12]}[kind]
                for i, v in enumerate(ids): m.pack(m.groups + i * 40, '<i', v)
            with self.subTest(kind=kind), self.assertRaises(UISchedulerRegistryError): m.run()

    def test_pair_sort_identity_count_and_descriptor_presence_are_required(self):
        for kind in ('count', 'empty', 'duplicate', 'reverse', 'absent', 'duplicate_record', 'unaligned_key'):
            m = Memory()
            if kind in ('count', 'empty'):
                m.pack(m.groups + 40 + 0x18, '<Q', 129 if kind == 'count' else 0)
            elif kind == 'duplicate': m.pack(m.pairs + 32, '<Q', m.k)
            elif kind == 'reverse': m.pack(m.pairs, '<Q', m.k + 32)
            elif kind == 'absent': m.pack(m.pairs + 16, '<Q', m.k + 8)
            elif kind == 'duplicate_record': m.pack(m.pairs + 40, '<Q', m.record)
            else: m.pack(m.pairs, '<Q', m.k - 15)
            with self.subTest(kind=kind), self.assertRaises(UISchedulerRegistryError): m.run()

    def test_record_links_cannot_be_confused_with_resource_vtables(self):
        for offset in (4, 8, 0x10):
            m = Memory(); m.pack(m.record + offset, '<I' if offset == 4 else '<Q', 0)
            with self.subTest(offset=offset), self.assertRaisesRegex(UISchedulerRegistryError, 'record_group_descriptor_registry_mismatch'): m.run()

    def test_vector_capacity_count_pointer_and_span_bounds(self):
        for name in ('pending', 'dispatch'):
            for kind in ('capacity', 'count', 'null', 'unaligned', 'overflow', 'zero_cap_pointer'):
                m = Memory(); offset = 0x18 if name == 'pending' else 0x30
                if kind == 'capacity': m.pack(m.record + offset, '<Q', 129)
                elif kind == 'count': m.pack(m.record + offset + 8, '<Q', 129)
                elif kind == 'null': m.pack(m.record + offset + 16, '<Q', 0)
                elif kind == 'unaligned': m.pack(m.record + offset + 16, '<Q', m.pending + 1)
                elif kind == 'overflow': m.pack(m.record + offset, '<3Q', 128, 1, module.MAX_USER_ADDRESS - 7)
                else: m.pack(m.record + offset, '<2Q', 0, 0)
                with self.subTest(name=name,kind=kind), self.assertRaises(UISchedulerRegistryError): m.run()

    def test_empty_unused_vector_and_retained_capacity_are_supported(self):
        for retained in (False, True):
            m = Memory(); m.set_vector('pending', [])
            if retained: m.pack(m.record + 0x18, '<3Q', 8, 0, m.pending)
            result = m.run()
            self.assertEqual(result['vectors']['pending']['count'], 0)
            self.assertTrue(result['dispatch_membership_verified'])

    def test_maximum_supported_arrays_stay_within_total_read_budget(self):
        m = Memory()
        m.write(m.groups, bytes(64 * 40))
        for i in range(64): m.pack(m.groups + i * 40, '<i', i - 32)
        selected_row = m.groups + (m.group + 32) * 40
        m.pack(m.g + 0x30, '<2Q', 64, m.groups)
        m.pack(selected_row + 0x18, '<2Q', 128, m.pairs)
        for i in range(128):
            key = m.k + (i - 64) * 8
            record = m.record if i == 64 else 0x4000000 + i * 0x100
            m.pack(m.pairs + i * 16, '<2Q', key, record)
        pending = [0x5000000 + i * 16 for i in range(128)]
        dispatch = [0x6000000 + i * 16 for i in range(128)]
        dispatch[1] = m.component + 0x80
        m.set_vector('pending', pending); m.set_vector('dispatch', dispatch)
        result = m.run()
        self.assertEqual((result['group_count'], result['pair_count']), (64, 128))
        self.assertEqual(result['vectors']['pending']['count'], 128)
        self.assertEqual(result['vectors']['dispatch']['count'], 128)
        self.assertLessEqual(result['read_count'], 1024)
        self.assertFalse(result['all_global_ui_callbacks_enumerated'])

    def test_duplicate_handles_within_and_across_vectors_are_rejected(self):
        for kind in ('within', 'across'):
            m = Memory()
            m.pack(m.dispatch + (16 if kind == 'within' else 0), '<Q', m.component + 0x80 if kind == 'within' else m.other_pending)
            with self.subTest(kind=kind), self.assertRaises(UISchedulerRegistryError): m.run()

    def test_current_and_peer_handle_state_group_index_and_lock_are_checked(self):
        for address_kind in ('current', 'other_pending', 'other_dispatch'):
            for kind in ('state', 'group', 'index', 'lock'):
                m = Memory();address={'current':m.component+0x80,'other_pending':m.other_pending,'other_dispatch':m.other_dispatch}[address_kind]
                state,index=(1,1) if address_kind=='current' else (2,0) if address_kind=='other_pending' else (1,0)
                value=m.handle(0 if kind=='state' else state, 19 if kind=='index' else index,
                               group=22 if kind=='group' else m.group,lock=int(kind=='lock'))
                m.pack(address,'<Q',value)
                with self.subTest(address=address_kind,kind=kind), self.assertRaises(UISchedulerRegistryError):m.run()

    def test_current_encoded_slot_must_point_to_exact_component_handle(self):
        m=Memory();m.pack(m.dispatch+8,'<Q',0)
        with self.assertRaisesRegex(UISchedulerRegistryError,'current_handle_not_at_encoded_vector_index'):m.run()

    def test_writer_locks_and_unsupported_exclusive_low_counts_are_rejected(self):
        for where in ('fast','slow','pending','dispatch'):
            for value in (0xf0000000,0x10000000,0xffffffff):
                m=Memory();address={'fast':m.g+0x60,'slow':m.g+0x64,'pending':m.record+0x48,'dispatch':m.record+0x4c}[where]
                m.pack(address,'<I',value)
                with self.subTest(where=where,value=value),self.assertRaisesRegex(UISchedulerRegistryError,'lock_busy_or_unverified'):m.run()
        for address_kind in ('slow','pending'):
            m=Memory();m.pack(m.g+0x64 if address_kind=='slow' else m.record+0x48,'<I',1)
            with self.assertRaises(UISchedulerRegistryError):m.run()

    def test_stable_reader_lock_counts_are_diagnostic_not_acquired_locks(self):
        m=Memory();m.pack(m.g+0x60,'<I',2);m.pack(m.record+0x4c,'<I',1)
        result=m.run();self.assertEqual(result['locks']['registry_fast']['low28_raw'],2)
        self.assertFalse(result['locks']['dispatch']['lock_acquired_by_reader'])

    def test_each_dependency_is_rechecked_and_any_late_change_discards(self):
        baseline=Memory();baseline.run()
        for target in list(baseline.counts):
            m=Memory()
            def mutate(fixture,key):
                if key==target and fixture.counts[key]==2:
                    address=fixture.base+key[1][0] if key[0]=='module' else key[1][0]
                    fixture.memory[address]^=1
            m.before_call=mutate
            with self.subTest(target=target),self.assertRaises(ValueError):m.run()

    def test_independent_owner_changes_are_not_replaced_with_fake_anchors(self):
        m=Memory()
        def mutate(fixture,key):
            if key[0]=='read' and key[1][0]==fixture.record+4:
                fixture.pack(fixture.pairs+24,'<Q',fixture.record+0x100)
        m.before_call=mutate
        with self.assertRaisesRegex(ValueError,'fixture_owner_changed'):m.run()

    def test_read_count_budget_includes_final_recheck(self):
        baseline=Memory();count=baseline.run()['read_count']
        self.assertEqual(Memory().run(max_reads=count)['read_count'],count)
        m=Memory()
        with self.assertRaisesRegex(UISchedulerRegistryError,'read_budget_exceeded'):m.run(max_reads=count-1)
        self.assertEqual(len(m.calls),count-1)

    def test_last_recheck_call_finishing_after_deadline_is_rejected(self):
        baseline=Memory();count=baseline.run()['read_count'];m=Memory();clock=[0.0]
        def late(fixture,key,raw):
            if len(fixture.calls)==count:clock[0]=4.0
            return raw
        m.after_call=late
        with patch.object(module.time,'monotonic',side_effect=lambda:clock[0]),self.assertRaisesRegex(UISchedulerRegistryError,'deadline_exceeded'):m.run()

    def test_final_report_construction_cannot_return_an_expired_result(self):
        with patch.object(module.time, 'monotonic', return_value=0.0) as clock:
            Memory().run()
            calls = clock.call_count
        with patch.object(module.time, 'monotonic', side_effect=[0.0] * (calls - 1) + [4.0]):
            with self.assertRaisesRegex(UISchedulerRegistryError, 'deadline_exceeded_at_return'):
                Memory().run()

    def test_short_nonbytes_and_callback_errors_are_not_success(self):
        for kind in ('short','nonbytes','raise'):
            m=Memory()
            def bad(fixture,key,raw):
                if kind=='raise':raise RuntimeError('fixture_access_denied')
                return raw[:-1] if kind=='short' else list(raw)
            m.after_call=bad
            with self.subTest(kind=kind),self.assertRaises(RuntimeError if kind=='raise' else UISchedulerRegistryError):m.run()

    def test_invalid_api_inputs_fail_before_any_read(self):
        good={'build_id':sc.BUILD_ID,'module_base':0x180000000,'component':0x2300000,'component_owner_slot':0x10000}
        changes=[('build_id','x'),('module_base',True),('module_base',0x180000008),('component',0),('component',-8),
                 ('component_owner_slot',1),('max_reads',True),('max_reads',0),('max_reads',1025),
                 ('max_seconds',True),('max_seconds',0),('max_seconds',float('nan')),('max_seconds',4)]
        for key,value in changes:
            m=Memory();args={**good,key:value}
            with self.subTest(key=key,value=value),self.assertRaises(UISchedulerRegistryError):read_ui_scheduler_registry(m.read,m.module_read,**args)
            self.assertEqual(m.calls,[])


if __name__ == '__main__':
    unittest.main()
