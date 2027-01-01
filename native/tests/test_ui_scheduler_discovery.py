"""Pure byte fixtures and optional closed replay; never access a process."""
import hashlib
import json
from pathlib import Path
import struct
import types
import unittest
from unittest.mock import patch

from native.hubs.scaleform import constants as sc
from native.hubs.scaleform import scheduler_discovery as module
from native.tests.test_ui_scheduler_registry import Memory
from native.hubs.scaleform.scheduler_registry import UISchedulerRegistryError


class DiscoveryMemory(Memory):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.set_vector('dispatch', [self.component + 0x80, 0])
        self.set_vector('pending', [self.other_pending])

    def add_group_component(self, group_index=0, *, component=0x7100000,
                            manager=0x7200000, arrays=0x7300000):
        row = self.groups + group_index * 40
        group_id = struct.unpack('<i', self.get(row, 4))[0]
        pair, record, dispatch = arrays, arrays + 0x100, arrays + 0x200
        self.pack(row + 0x18, '<2Q', 1, pair)
        self.pack(pair, '<2Q', self.k, record)
        self.write(record, bytes(0x50))
        self.pack(record + 4, '<i2Q', group_id, self.k, self.g + 0x68)
        self.pack(record + 0x30, '<3Q', 1, 1, dispatch)
        self.pack(dispatch, '<Q', component + 0x80)
        self.write(component, bytes(0x158)); self.write(manager, bytes(0x798))
        for offset, vt in sc.COMPONENT_VTABLES.items():
            self.pack(component + offset, '<Q', self.base + vt)
        self.pack(component + 0x150, '<Q', manager)
        self.pack(component + 0x80, '<Q', self.handle(1, 0, group=group_id))
        self.pack(manager, '<Q', self.base + sc.MANAGER_VTABLE_RVA)
        self.pack(manager + 0x760, '<Q', component)
        self.pack(manager + 0x790, '<Q', component + 0x58)
        return {'component': component, 'manager': manager, 'pair': pair,
                'record': record, 'dispatch': dispatch, 'group': group_id}

    def run(self, **kwargs):
        return module.read_ui_scheduler_components(self.read, self.module_read,
            build_id=sc.BUILD_ID, module_base=self.base, **kwargs)


class UISchedulerDiscoveryTests(unittest.TestCase):
    def test_real_forward_owner_chain_and_all_dependencies_rechecked(self):
        m = DiscoveryMemory(); result = m.run(); c = result['components'][0]
        self.assertEqual(result['component_count'], 1)
        self.assertEqual(c['component'], hex(m.component))
        self.assertEqual(c['component_owner_slot'], hex(m.manager + 0x760))
        self.assertEqual(c['manager_owner_slot'], hex(m.component + 0x150))
        self.assertEqual(c['handle_owner_slot'], hex(m.dispatch))
        self.assertEqual(c['registration_state'], 'dispatch')
        h = m.component + 0x80
        self.assertIn(('read', (h + 0xd0, 8, m.dispatch, h, 0xd8)), m.calls)
        self.assertIn(('read', (m.manager + 0x760, 8, h + 0xd0, m.manager, 0x798)), m.calls)
        self.assertIn(('read', (m.component, 8, m.manager + 0x760, m.component, 0x158)), m.calls)
        for kind, args in m.calls:
            if kind == 'read':
                address, size, slot, owner, span = args
                self.assertGreaterEqual(address, owner)
                self.assertLessEqual(address + size, owner + span)
                if address == m.component:
                    self.assertEqual(slot, m.manager + 0x760)
        self.assertEqual(set(m.counts.values()), {2})
        self.assertEqual(result['read_count'], 2 * result['dependency_recheck']['unique_dependencies'])
        self.assertEqual(result['status'], 'pending_packet_validation')
        self.assertTrue(result['caller_native_end_required'])
        self.assertTrue(result['caller_coordinator_recheck_required'])
        self.assertTrue(result['all_group_pair_tables_read'])
        for key in ('product_eligible', 'global_uniqueness_verified', 'active_input_owner_verified',
                    'input_delivery_verified', 'modal_order_verified', 'atomic_snapshot',
                    'aba_excluded', 'callback_execution_observed', 'all_global_ui_callbacks_enumerated'):
            self.assertIs(result[key], False)
        self.assertIsNone(result['generation'])

    def test_discovers_exact_descriptor_in_other_signed_group_without_seed(self):
        m = DiscoveryMemory(); other = m.add_group_component(); result = m.run()
        self.assertEqual([x['group_id'] for x in result['components']], [-2, 7])
        self.assertEqual([x['component'] for x in result['components']],
                         [hex(other['component']), hex(m.component)])
        self.assertEqual(result['records'][0]['record_owner_slot'], hex(other['pair'] + 8))

    def test_relocated_module_heap_and_negative_group(self):
        for base, shift in ((0x7ff500000000, 0x123000000), (0x200000000, 0x3000000)):
            m = DiscoveryMemory(base=base, shift=shift, group=-1)
            result = m.run()
            self.assertEqual(result['module_base'], hex(base))
            self.assertEqual(result['components'][0]['group_id'], -1)
            self.assertEqual(result['components'][0]['component'], hex(m.component))

    def test_missing_descriptor_and_empty_pair_group_do_not_guess_component(self):
        m = DiscoveryMemory(); m.pack(m.pairs + 16, '<Q', m.k + 8)
        result = m.run()
        self.assertEqual(result['components'], [])
        self.assertEqual(result['records'], [])
        self.assertTrue(result['all_group_pair_tables_read'])
        # Unrelated descriptor records are deliberately not initialized/read.
        self.assertFalse(any(kind == 'read' and args[0] == m.record + 4 for kind, args in m.calls))

    def test_pending_is_checked_without_following_manager_and_holes_are_kept(self):
        m = DiscoveryMemory(); result = m.run()
        pending = result['records'][0]['vectors']['pending']['entries'][0]
        self.assertFalse(pending['component_type_verified'])
        self.assertFalse(result['pending_handles_followed_to_components'])
        self.assertEqual(result['records'][0]['vectors']['dispatch']['entries'][1]['state'], 'null_hole')
        self.assertFalse(any(kind == 'read' and args[0] == m.other_pending + 0xd0 for kind, args in m.calls))
        m = DiscoveryMemory(); m.set_vector('dispatch', [])
        self.assertEqual(m.run()['components'], [])

    def test_retained_empty_capacity_and_reader_counts_are_preserved(self):
        m = DiscoveryMemory(); m.set_vector('pending', [])
        m.pack(m.record + 0x18, '<3Q', 16, 0, m.pending)
        m.pack(m.g + 0x60, '<I', 3); m.pack(m.record + 0x4c, '<I', 5)
        result = m.run()
        self.assertEqual(result['locks']['registry_fast']['low28_raw'], 3)
        self.assertEqual(result['records'][0]['locks']['dispatch']['low28_raw'], 5)

    def test_unknown_bit31_not_interpreted_as_focus_or_enablement(self):
        m = DiscoveryMemory(); m.pack(m.component + 0x80, '<Q', m.handle(1, 0, bit31=1))
        row = m.run()['components'][0]
        self.assertEqual(row['handle']['bit31_raw'], 1)
        self.assertNotIn('focused', row); self.assertNotIn('enabled', row)

    def test_descriptor_callback_binding_is_required(self):
        for address in ('key_object', 'callback'):
            m = DiscoveryMemory()
            m.pack(m.k - 8 if address == 'key_object' else m.base + sc.DESCRIPTOR_VTABLE_RVA, '<Q', 0)
            with self.subTest(address=address), self.assertRaisesRegex(ValueError, 'descriptor_callback_type_mismatch'):
                m.run()

    def test_all_group_counts_order_and_arrays_are_validated(self):
        for kind in ('zero', 'large', 'reverse', 'duplicate', 'null', 'unaligned', 'overflow', 'same_array'):
            m = DiscoveryMemory()
            if kind in ('zero', 'large'): m.pack(m.g + 0x30, '<Q', 0 if kind == 'zero' else 65)
            elif kind in ('reverse', 'duplicate'): m.pack(m.groups, '<i', 20 if kind == 'reverse' else 7)
            elif kind == 'null': m.pack(m.g + 0x38, '<Q', 0)
            elif kind == 'unaligned': m.pack(m.g + 0x38, '<Q', m.groups + 1)
            elif kind == 'overflow': m.pack(m.g + 0x38, '<Q', module.MAX_USER_ADDRESS - 7)
            else: m.pack(m.groups + 0x18, '<2Q', 3, m.pairs)
            with self.subTest(kind=kind), self.assertRaises(ValueError): m.run()

    def test_all_pair_tables_are_validated_even_without_ui_key(self):
        for kind in ('count', 'reverse', 'duplicate', 'record_alias', 'bad_pointer'):
            m = DiscoveryMemory(); pair = 0x6000000
            m.pack(m.groups + 0x18, '<2Q', 2, pair)
            m.pack(pair, '<4Q', m.k + 0x100, 0x6001000, m.k + 0x200, 0x6002000)
            if kind == 'count': m.pack(m.groups + 0x18, '<Q', 129)
            elif kind == 'reverse': m.pack(pair, '<Q', m.k + 0x300)
            elif kind == 'duplicate': m.pack(pair + 16, '<Q', m.k + 0x100)
            elif kind == 'record_alias': m.pack(pair + 24, '<Q', 0x6001000)
            else: m.pack(pair + 24, '<Q', 0x6002001)
            with self.subTest(kind=kind), self.assertRaises(ValueError): m.run()

    def test_maximum_group_and_pair_tables_are_all_read_without_following_other_descriptors(self):
        m = DiscoveryMemory(); m.pack(m.g + 0x30, '<2Q', 64, m.groups)
        m.write(m.groups, bytes(64 * 40))
        for group_index in range(64):
            row, pair = m.groups + group_index * 40, 0x20000000 + group_index * 0x10000
            m.pack(row, '<i', group_index - 32)
            m.pack(row + 0x18, '<2Q', 128, pair)
            for index in range(128):
                m.pack(pair + index * 16, '<2Q', m.k + 0x1000 + index * 8,
                       0x50000000 + group_index * 0x10000 + index * 0x100)
        result = m.run()
        self.assertEqual(result['group_count'], 64)
        self.assertEqual(result['components'], [])
        self.assertEqual(result['read_count'], 138)
        self.assertEqual(sum(kind == 'read' and args[1] == 2048 for kind, args in m.calls), 128)

    def test_group_record_descriptor_and_registry_backlinks_are_exact(self):
        for offset in (4, 8, 0x10):
            m = DiscoveryMemory(); m.pack(m.record + offset, '<I' if offset == 4 else '<Q', 0)
            with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, 'record_group_descriptor_registry_mismatch'):
                m.run()

    def test_same_ui_record_cannot_be_aliased_by_another_group(self):
        m = DiscoveryMemory(); other = m.add_group_component()
        m.pack(m.pairs + 24, '<Q', other['record'])
        with self.assertRaisesRegex(ValueError, 'ui_record_duplicated_across_groups'): m.run()

    def test_busy_writer_or_unverified_exclusive_lock_is_rejected(self):
        for where in ('fast', 'slow', 'pending', 'dispatch'):
            for value in (0xf0000000, 0x10000000):
                m = DiscoveryMemory()
                address = {'fast': m.g + 0x60, 'slow': m.g + 0x64,
                           'pending': m.record + 0x48, 'dispatch': m.record + 0x4c}[where]
                m.pack(address, '<I', value)
                with self.subTest(where=where, value=value), self.assertRaisesRegex(ValueError, 'lock_busy'):
                    m.run()
        for where in ('slow', 'pending'):
            m = DiscoveryMemory(); m.pack(m.g + 0x64 if where == 'slow' else m.record + 0x48, '<I', 1)
            with self.assertRaises(ValueError): m.run()

    def test_vector_count_capacity_and_null_overflow_are_bounded(self):
        for offset in (0x18, 0x30):
            for kind in ('count', 'capacity', 'null', 'unaligned', 'overflow', 'zero_capacity'):
                m = DiscoveryMemory()
                if kind == 'count': m.pack(m.record + offset + 8, '<Q', 129)
                elif kind == 'capacity': m.pack(m.record + offset, '<Q', 129)
                elif kind == 'null': m.pack(m.record + offset + 16, '<Q', 0)
                elif kind == 'unaligned': m.pack(m.record + offset + 16, '<Q', m.pending + 1)
                elif kind == 'overflow': m.pack(m.record + offset, '<3Q', 128, 1, module.MAX_USER_ADDRESS - 7)
                else: m.pack(m.record + offset, '<2Q', 0, 0)
                with self.subTest(offset=offset, kind=kind), self.assertRaises(ValueError): m.run()

    def test_handle_state_group_index_lock_are_checked_in_both_vectors(self):
        for pending in (False, True):
            for kind in ('state', 'group', 'index', 'lock'):
                m = DiscoveryMemory(); state = 2 if pending else 1
                m.pack(m.other_pending if pending else m.component + 0x80, '<Q',
                       m.handle(0 if kind == 'state' else state, 8 if kind == 'index' else 0,
                                group=8 if kind == 'group' else m.group, lock=int(kind == 'lock')))
                with self.subTest(pending=pending, kind=kind), self.assertRaisesRegex(ValueError, 'handle_state_group_or_index_mismatch'):
                    m.run()

    def test_duplicate_handle_across_groups_or_vectors_or_slots_is_rejected(self):
        for kind in ('slot', 'vector', 'group'):
            m = DiscoveryMemory()
            if kind == 'slot': m.pack(m.dispatch + 8, '<Q', m.component + 0x80)
            elif kind == 'vector': m.pack(m.dispatch, '<Q', m.other_pending)
            else:
                other = m.add_group_component()
                m.pack(m.dispatch, '<Q', other['component'] + 0x80)
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, 'handle_duplicated'):
                m.run()

    def test_component_and_manager_types_and_round_trip_are_required(self):
        for kind in ('c0', 'c8', 'c58', 'u0', 'u760', 'u790', 'null_u', 'unaligned_u'):
            m = DiscoveryMemory()
            address = {'c0': m.component, 'c8': m.component + 8, 'c58': m.component + 0x58,
                       'u0': m.manager, 'u760': m.manager + 0x760, 'u790': m.manager + 0x790,
                       'null_u': m.component + 0x150, 'unaligned_u': m.component + 0x150}[kind]
            m.pack(address, '<Q', m.manager + 1 if kind == 'unaligned_u' else 0)
            with self.subTest(kind=kind), self.assertRaises(ValueError): m.run()

    def test_valid_typed_manager_backlink_to_other_component_is_rejected(self):
        m = DiscoveryMemory(); m.pack(m.manager + 0x760, '<Q', m.component + 0x1000)
        with self.assertRaisesRegex(ValueError, 'component_handle_address_mismatch'): m.run()
        self.assertFalse(any(kind == 'read' and args[0] == m.component + 0x1000 for kind, args in m.calls))

    def test_component_count_bound_never_returns_partial_results(self):
        m = DiscoveryMemory(); m.add_group_component()
        with patch.object(module, 'MAX_COMPONENTS', 1), self.assertRaisesRegex(ValueError, 'component_count_exceeded'):
            m.run()

    def test_dependency_and_owner_change_during_final_recheck_fail(self):
        for kind in ('module', 'component', 'owner'):
            m = DiscoveryMemory()
            def change(memory, key):
                if memory.counts[key] != 2: return
                reader, args = key
                if kind == 'module' and reader == 'module' and args[0] == sc.REGISTRY_RVA + 0x30:
                    memory.pack(memory.g + 0x30, '<Q', 2)
                elif kind == 'component' and reader == 'read' and args[0] == memory.component:
                    memory.pack(memory.component, '<Q', 0)
                elif kind == 'owner' and reader == 'read' and args[0] == memory.component:
                    memory.pack(memory.manager + 0x760, '<Q', memory.component + 0x1000)
            m.before_call = change
            with self.subTest(kind=kind), self.assertRaises(ValueError): m.run()

    def test_same_handle_read_through_two_owners_cannot_disagree(self):
        m = DiscoveryMemory()
        def corrupt(memory, key, raw):
            if key[0] == 'read' and key[1][0] == memory.component + 0x80 and key[1][2] == memory.manager + 0x760:
                return struct.pack('<Q', memory.handle(1, 1))
            return raw
        m.after_call = corrupt
        with self.assertRaisesRegex(ValueError, 'overlapping_dependency_changed'): m.run()

    def test_callback_exception_short_or_nonbyte_response_is_not_a_candidate(self):
        for kind in ('exception', 'short', 'type'):
            m = DiscoveryMemory()
            def corrupt(memory, key, raw):
                if kind == 'exception': raise RuntimeError('synthetic_reader_failed')
                return raw[:-1] if kind == 'short' else 'not_bytes'
            m.after_call = corrupt
            with self.subTest(kind=kind), self.assertRaises((ValueError, RuntimeError)): m.run()

    def test_read_budget_includes_every_final_dependency(self):
        baseline = DiscoveryMemory().run()['read_count']
        self.assertEqual(DiscoveryMemory().run(max_reads=baseline)['read_count'], baseline)
        with self.assertRaisesRegex(ValueError, 'read_budget_exceeded'):
            DiscoveryMemory().run(max_reads=baseline - 1)

    def test_deadline_after_callback_and_final_return_are_enforced(self):
        clock = [0.0]; m = DiscoveryMemory()
        def delay(memory, key, raw): clock[0] = 3.01; return raw
        m.after_call = delay
        with patch('native.hubs.scaleform.scheduler_registry.time.monotonic', lambda: clock[0]):
            with self.assertRaisesRegex(ValueError, 'deadline_exceeded'): m.run()
        import time
        actual = time.monotonic
        with patch.object(module, 'time', types.SimpleNamespace(monotonic=lambda: actual() + 10)):
            with self.assertRaisesRegex(ValueError, 'deadline_exceeded_at_return'): DiscoveryMemory().run()

    def test_invalid_arguments_do_not_read(self):
        for kwargs in ({'build_id': 'other'}, {'module_base': True}, {'module_base': 0x180000008},
                       {'max_reads': True}, {'max_reads': 4097}, {'max_reads': 0},
                       {'max_seconds': float('nan')}, {'max_seconds': 3.1}, {'max_seconds': False},
                       {'read': None}, {'module_read': None}):
            m = DiscoveryMemory()
            args = dict(read=m.read, module_read=m.module_read, build_id=sc.BUILD_ID, module_base=m.base)
            args.update(kwargs)
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError): module.read_ui_scheduler_components(**args)
            self.assertEqual(m.calls, [])

    def test_unread_other_group_in_closed_selected_registry_packet_stays_missing(self):
        folder = Path(__file__).resolve().parents[2] / 'runtime/sessions/20261103T235244Z-ada48247/internal/general-controls-scheduler-registry-01'
        if not (folder / 'reads.jsonl').is_file(): self.skipTest('closed local evidence absent')
        paths = [folder / 'summary.json', folder / 'reads.jsonl']
        original = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
        summary = json.loads(paths[0].read_text(encoding='utf-8'))
        rows = [json.loads(line) for line in paths[1].read_text(encoding='utf-8').splitlines()]
        self.assertTrue(summary['complete']); self.assertTrue(summary['packet_end']['validated'])
        memory = {}
        for row in rows:
            if row['kind'] not in ('native_pending_sample', 'native_pending_module_sample'): continue
            payload = row['payload']; address = int(payload['address'], 16)
            for i, byte in enumerate(bytes.fromhex(payload['bytes_hex'])):
                self.assertEqual(memory.get(address + i, byte), byte)
                memory[address + i] = byte
        def get(address, size):
            try: return bytes(memory[address + i] for i in range(size))
            except KeyError as exc: raise LookupError('closed_source_missing_bytes') from exc
        base = int(summary['module_base'], 16)
        def read(address, size, slot, owner, span):
            self.assertEqual(int.from_bytes(get(slot, 8), 'little'), owner)
            self.assertGreaterEqual(address, owner)
            self.assertLessEqual(address + size, owner + span)
            return get(address, size)
        with self.assertRaisesRegex(LookupError, 'closed_source_missing_bytes'):
            module.read_ui_scheduler_components(read, lambda rva, size: get(base + rva, size),
                build_id=summary['build_id'], module_base=base)
        self.assertEqual(original, {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})


if __name__ == '__main__':
    unittest.main()
