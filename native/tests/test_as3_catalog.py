"""Independent byte fixtures for AS3 slot catalog bounds and type distinctions."""
import struct
import unittest

from native.hubs.scaleform.as3_catalog import catalog_slots, decode_slot_rows, qualified_class_name
from native.hubs.scaleform.constants import BUILD_ID


class MemoryFixture:
    def __init__(self):
        self.data = bytearray(0x10000)
        self.reads = []
        self.instance, self.traits, self.owner = 0x1000, 0x2000, 0x800
        self.pack(self.owner, '<Q', self.instance)
        self.pack(self.instance + 0x28, '<Q', self.traits)
        self.pack(self.traits + 0x28, '<4Q', 2, 0x3028, 0x4000, 2)
        self.pack(0x3028, '<4Q', 0, 0, 0x5000, 2)
        self.slot(0x4000, 0x6000, 0x8000, 'focused', 5, 0x100)
        self.slot(0x4040, 0x6040, 0x8040, 'getter', 12, 999999)
        self.slot(0x5000, 0x6080, 0x8080, 'selectedIndex', 6, 0x104)
        self.slot(0x5040, 0x60c0, 0x80c0, 'opaque', 3, 0x108)
        self.pack(self.instance + 0x100, '<B', 1)
        self.pack(self.instance + 0x104, '<i', -3)

    def pack(self, address, fmt, *values):
        struct.pack_into(fmt, self.data, address, *values)

    def slot(self, address, node, text_address, name, kind, offset):
        encoded = name.encode('utf-8')
        self.pack(address, '<QqIi', node, -1, kind << 6, offset)
        self.pack(node, '<Q', text_address)
        self.pack(node + 32, '<I', len(encoded))
        self.data[text_address:text_address + len(encoded)] = encoded

    def read(self, address, size, slot, owner, span):
        self.reads.append((address, size))
        if struct.unpack_from('<Q', self.data, slot)[0] != owner:
            raise RuntimeError('owner_anchor_mismatch')
        if not 0 < size <= 4096 or address < owner or address + size > owner + span:
            raise AssertionError('unbounded fixture read')
        return bytes(self.data[address:address + size])

    def catalog(self, **options):
        return catalog_slots(self.read, build_id=BUILD_ID, instance=self.instance,
                             instance_owner_slot=self.owner, traits=self.traits, **options)


class AS3CatalogTests(unittest.TestCase):
    def test_slot_name_reads_recheck_pointer_and_length_under_the_row_owner(self):
        for changed_offset, valid in ((0x18, True), (0, False), (0x20, False)):
            with self.subTest(changed_offset=changed_offset):
                memory = MemoryFixture()
                requests = []

                def changing_read(*request):
                    requests.append(request)
                    result = memory.read(*request)
                    if request[:2] == (0x8000, len('focused')):
                        memory.data[0x6000 + changed_offset] ^= 1
                    return result

                def observe():
                    return catalog_slots(changing_read, build_id=BUILD_ID, instance=memory.instance,
                        instance_owner_slot=memory.owner, traits=memory.traits,
                        _slot_name_full_header_nodes=frozenset())

                if valid:
                    result = observe()
                    self.assertEqual(result['containers'][0]['slots'][0]['name'], 'focused')
                    self.assertEqual(requests.count((0x6000, 8, 0x4000, 0x6000, 40)), 2)
                    self.assertEqual(requests.count((0x6020, 4, 0x4000, 0x6000, 40)), 2)
                else:
                    with self.assertRaisesRegex(ValueError, 'catalog_string_header_changed'):
                        observe()

    def test_inherited_data_fields_and_methods_remain_distinct(self):
        memory = MemoryFixture()
        result = memory.catalog(read_values=True)
        self.assertEqual(result['total_slots'], 4)
        slots = [slot for container in result['containers'] for slot in container['slots']]
        self.assertEqual([slot['name'] for slot in slots], ['focused', 'selectedIndex', 'opaque'])
        self.assertEqual(slots[0]['value']['value'], True)
        self.assertEqual(slots[1]['value']['value'], -3)
        self.assertEqual(slots[2]['value']['state'], 'uninterpreted')
        self.assertIsNone(result['runtime_semantics'])
        self.assertFalse(result['product_eligible'])
        self.assertFalse(result['atomic_snapshot'])
        result = memory.catalog(include_methods=True, read_values=True)
        method = result['containers'][0]['slots'][1]
        self.assertEqual(method['offset_or_index'], 999999)
        self.assertEqual(method['value']['state'], 'uninterpreted')
        result = memory.catalog(include_methods=True, method_containers={0x3028})
        self.assertEqual(result['containers'][0]['retained_count'], 1)
        memory.pack(memory.owner, '<Q', memory.instance | 1)
        result = memory.catalog(read_values=True, expected_instance_owner=memory.instance | 1)
        self.assertEqual(result['containers'][0]['slots'][0]['value']['value'], True)
        memory.pack(0x4050, '<I', 10 << 6)
        result = memory.catalog(expected_instance_owner=memory.instance | 1)
        self.assertEqual(result['containers'][0]['slots'][1]['storage'], 'c_string_pointer')

    def test_rejects_cycles_changed_arrays_and_unbounded_counts(self):
        memory = MemoryFixture()
        memory.pack(0x3030, '<Q', 0x2028)
        with self.assertRaisesRegex(ValueError, 'slot_container_cycle'):
            memory.catalog()
        memory = MemoryFixture()
        memory.pack(0x2040, '<Q', 1000000)
        with self.assertRaisesRegex(ValueError, 'slot_count_exceeds_limit'):
            memory.catalog()
        memory = MemoryFixture()
        original, seen = memory.read, 0

        def changing(address, size, *owner):
            nonlocal seen
            if address == 0x4000:
                seen += 1
                if seen == 2:
                    memory.data[0x407f] ^= 1
            return original(address, size, *owner)

        memory.read = changing
        with self.assertRaisesRegex(ValueError, 'slot_array_changed'):
            memory.catalog()

    def test_rejects_build_identity_and_out_of_span_data_offsets(self):
        memory = MemoryFixture()
        with self.assertRaisesRegex(ValueError, 'unsupported_build'):
            catalog_slots(memory.read, build_id='0' * 64, instance=memory.instance,
                          instance_owner_slot=memory.owner, traits=memory.traits)
        memory.pack(memory.instance + 0x28, '<Q', 0x9000)
        with self.assertRaisesRegex(ValueError, 'instance_traits_changed'):
            memory.catalog()
        memory = MemoryFixture()
        memory.pack(0x4014, '<i', 70000)
        with self.assertRaisesRegex(ValueError, 'catalog_field_offset_outside_instance_span'):
            memory.catalog(read_values=True)
        with self.assertRaisesRegex(ValueError, 'slot_rows_not_aligned'):
            decode_slot_rows(b'bad', 0)

    def qname_fixture(self):
        memory = MemoryFixture()
        module = 0x140000000
        memory.pack(memory.traits, '<Q', module + 0x04eaa590)
        memory.pack(memory.traits + 0xd8, '<2Q', 0x9000, 0x6100)
        memory.pack(0x9038, '<Q', 0x6140)
        memory.slot(0x7000, 0x6100, 0x8100, 'MenuItem', 9, 0)
        memory.slot(0x7040, 0x6140, 0x8140, 'game.ui', 9, 0)
        args = dict(build_id=BUILD_ID, module_base=module, traits=memory.traits,
                    traits_owner_slot=memory.instance + 0x28)
        return memory, args

    def test_qualified_name_uses_verified_namespace_and_name_nodes(self):
        memory, args = self.qname_fixture()
        result = qualified_class_name(memory.read, **args)
        self.assertEqual(result['qualified_name'], 'game.ui::MenuItem')
        self.assertIsNone(result['runtime_semantics'])
        memory.pack(0x6160, '<I', 0)
        self.assertEqual(qualified_class_name(memory.read, **args)['qualified_name'], 'MenuItem')
        memory.pack(memory.traits, '<Q', args['module_base'])
        with self.assertRaisesRegex(ValueError, 'classname_traits_type_unverified'):
            qualified_class_name(memory.read, **args)

    def test_qname_uri_checks_only_consumed_fields_through_actual_owner(self):
        memory, args = self.qname_fixture()
        requests = []

        def read(*request):
            requests.append(request)
            value = memory.read(*request)
            if request[0] == 0x8140:
                memory.pack(0x6158, '<I', 477)
            return value

        memory.pack(0x6158, '<I', 476)
        result = qualified_class_name(read, **args)
        self.assertEqual(result['qualified_name'], 'game.ui::MenuItem')
        self.assertEqual([r for r in requests if 0x6140 <= r[0] < 0x6168], [
            (0x6140, 8, 0x9038, 0x6140, 40), (0x6160, 4, 0x9038, 0x6140, 40),
            (0x6140, 8, 0x9038, 0x6140, 40), (0x6160, 4, 0x9038, 0x6140, 40),
        ])
        self.assertIn((0x8140, 7, 0x6140, 0x8140, 7), requests)
        self.assertIn((0x6100, 40), memory.reads)

    def test_qname_uri_rejects_changed_pointer_length_or_owner(self):
        for location, fmt, value, message in (
                (0x6140, '<Q', 0x8240, 'classname_node_changed'),
                (0x6160, '<I', 3, 'classname_node_changed'),
                (0x9038, '<Q', 0x6200, 'owner_anchor_mismatch')):
            with self.subTest(location=location):
                memory, args = self.qname_fixture()

                def read(*request):
                    raw = memory.read(*request)
                    if request[0] == 0x8140:
                        memory.pack(location, fmt, value)
                    return raw

                with self.assertRaisesRegex((ValueError, RuntimeError), message):
                    qualified_class_name(read, **args)


if __name__ == '__main__':
    unittest.main()
