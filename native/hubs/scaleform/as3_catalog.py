"""Bounded AS3 slot research for one verified display/instance connection.

This module does not open a process. The caller supplies its owned read session.
Layouts are specific to the recorded ed5a8f8c... EXE. Results remain research
candidates; properties named focus or selected are not product semantics.
"""
from __future__ import annotations

import hashlib
import math
import struct
from typing import Any, Callable, Sequence


from native.hubs.scaleform.constants import (
    is_scaleform_build_supported,
    resolve_scaleform_profile,
)

USER_LIMIT = 1 << 47
Reader = Callable[[int, int, int, int, int], bytes]


def u64(raw: bytes, offset: int = 0) -> int:
    return struct.unpack_from('<Q', raw, offset)[0]
KINDS = {
    1: 'value_array_index', 2: 'value_inline', 3: 'reference_wrapper',
    4: 'object_pointer', 5: 'boolean', 6: 'int32', 7: 'uint32',
    8: 'number', 9: 'string_node', 10: 'c_string_pointer',
    11: 'method', 12: 'getter', 13: 'setter', 14: 'getter_setter',
}


def _namespace_uri_header(read: Reader, node: int, slot: int, *, with_hash: bool = False):
    """Read consumed URI fields under the current namespace's actual owner slot."""
    pointer, = struct.unpack('<Q', read(node, 8, slot, node, 40))
    if with_hash:
        hash_value, length = struct.unpack('<2I', read(node + 0x1c, 8, slot, node, 40))
        return pointer, length, hash_value
    length, = struct.unpack('<I', read(node + 0x20, 4, slot, node, 40))
    return pointer, length, None


def qualified_class_name(read: Reader, *, build_id: str, module_base: int,
                         traits: int, traits_owner_slot: int, max_bytes: int = 512) -> dict:
    """Read the verified custom InstanceTraits name/namespace without a VM call."""
    profile = resolve_scaleform_profile(build_id)
    if profile is None:
        raise ValueError('unsupported_build')
    if not 1 <= max_bytes <= 4096:
        raise ValueError('classname_limit_invalid')

    def block(address, size, slot, owner, span):
        value = read(address, size, slot, owner, span)
        if len(value) != size:
            raise ValueError('classname_short_read')
        return value

    def text(node, anchor, *, namespace_uri=False):
        if not node:
            raise ValueError('classname_node_absent')

        def fields():
            if namespace_uri:
                return _namespace_uri_header(block, node, anchor)[:2]
            header = block(node, 40, anchor, node, 40)
            return struct.unpack_from('<Q', header)[0], struct.unpack_from('<I', header, 32)[0]

        pointer, size = fields()
        if size > max_bytes:
            raise ValueError('classname_exceeds_limit')
        value = block(pointer, size, node, pointer, size).decode('utf-8', 'strict') if size else ''
        if fields() != (pointer, size):
            raise ValueError('classname_node_changed')
        return value

    vtable = block(traits, 8, traits_owner_slot, traits, 0xe8)
    if struct.unpack('<Q', vtable)[0] != module_base + profile.as3_traits_vtable:
        raise ValueError('classname_traits_type_unverified')
    links = block(traits + 0xd8, 16, traits_owner_slot, traits, 0xe8)
    namespace, name_node = struct.unpack('<2Q', links)
    if not namespace:
        raise ValueError('classname_namespace_absent')
    name = text(name_node, traits + 0xe0)
    uri_pointer = block(namespace + 0x38, 8, traits + 0xd8, namespace, 0x40)
    uri = text(struct.unpack('<Q', uri_pointer)[0], namespace + 0x38, namespace_uri=True)
    if (block(traits + 0xd8, 16, traits_owner_slot, traits, 0xe8) != links or
            block(traits, 8, traits_owner_slot, traits, 0xe8) != vtable):
        raise ValueError('classname_owner_changed')
    return {'name': name, 'namespace': uri, 'qualified_name': (uri + '::' if uri else '') + name,
            'build_id': build_id, 'traits': hex(traits), 'source': 'native_research',
            'product_eligible': False, 'runtime_semantics': None, 'object_lifetime': 'unproven'}


def decode_slot_rows(data: bytes, base_index: int) -> list[dict]:
    if len(data) % 64:
        raise ValueError('slot_rows_not_aligned')
    rows = []
    for relative in range(len(data) // 64):
        raw = data[relative * 64:(relative + 1) * 64]
        flags, offset = struct.unpack_from('<Ii', raw, 16)
        kind = (flags >> 6) & 31
        if kind >= 16:
            kind -= 32
        rows.append({
            'index': base_index + relative, 'relative_index': relative,
            'name_node': struct.unpack_from('<Q', raw)[0],
            'next_index': struct.unpack_from('<q', raw, 8)[0],
            'flags': flags, 'storage_kind': kind,
            'storage': KINDS.get(kind, 'unknown'), 'offset_or_index': offset,
            'namespace_pointer': struct.unpack_from('<Q', raw, 24)[0],
            'raw_hex': raw.hex(),
        })
    return rows


def catalog_slots(read: Reader, *, build_id: str, instance: int, instance_owner_slot: int,
                  traits: int, max_depth: int = 12, max_slots: int = 1024,
                  include_methods: bool = False, read_values: bool = False,
                  instance_span: int = 65536, max_name_bytes: int = 256,
                  expected_instance_owner: int | None = None,
                  method_containers: set[int] | None = None,
                  _slot_name_full_header_nodes: frozenset[int] | None = None,
                  read_many: Callable[[Sequence[tuple[int, int, int, int, int]]], Sequence[bytes]] | None = None) -> dict:
    """Enumerate verified slot-container links, optionally reading primitive fields.

    The caller must have verified I→S and S+0x88→D. A parent container pointer
    is used as-is; it is not assumed to be a complete Traits object address.
    Method indices and unsupported reference wrappers are never field offsets.
    """
    profile = resolve_scaleform_profile(build_id)
    if profile is None:
        raise ValueError('unsupported_build')
    if not 1 <= max_depth <= 32 or not 1 <= max_slots <= 4096:
        raise ValueError('catalog_limits_invalid')
    if not 144 <= instance_span <= 1048576 or not 1 <= max_name_bytes <= 4096:
        raise ValueError('catalog_limits_invalid')
    if (_slot_name_full_header_nodes is not None and
            (include_methods or type(_slot_name_full_header_nodes) is not frozenset
             or len(_slot_name_full_header_nodes) > 4096
             or any(type(node) is not int or node <= 0 for node in _slot_name_full_header_nodes))):
        raise ValueError('catalog_private_slot_name_options_invalid')
    if min(instance, instance_owner_slot, traits) <= 0:
        raise ValueError('catalog_identity_invalid')
    expected_instance_owner = instance if expected_instance_owner is None else expected_instance_owner
    if expected_instance_owner not in (instance, instance | 1):
        raise ValueError('catalog_owner_tag_invalid')
    owner_span = instance_span - (expected_instance_owner - instance)
    if read_many is None:
        read_many = getattr(read, 'read_many', None)
    if not callable(read_many):
        read_many = None

    def block(address, size, slot, owner, span):
        if size < 1 or size > 4096 or address < owner or address + size > owner + span:
            raise ValueError('catalog_read_outside_owner')
        value = read(address, size, slot, owner, span)
        if len(value) != size:
            raise ValueError('catalog_short_read')
        return value

    def _resolve_batch_bytes_cap(fn) -> int:
        explicit = getattr(fn, 'max_batch_bytes', None)
        if type(explicit) is int and explicit > 0:
            return min(explicit, 262144)
        owner_obj = getattr(fn, '__self__', None)
        if owner_obj is not None:
            sess = getattr(owner_obj, 'session', owner_obj)
            if hasattr(owner_obj, 'session') and hasattr(owner_obj, 'limits'):
                cap = getattr(sess, 'max_read_batch_bytes', 32768)
                return min(cap, 32768) if type(cap) is int and cap > 0 else 32768
            eff = getattr(sess, 'effective_max_batch_bytes', None)
            if type(eff) is int and eff > 0:
                return min(eff, 262144)
            cap = getattr(sess, 'max_read_batch_bytes', None)
            if type(cap) is int and cap > 0:
                return min(cap, 32768)
        return 32768

    max_batch_bytes = _resolve_batch_bytes_cap(read_many) if read_many is not None else 32768

    def batch_blocks(keys: Sequence[tuple[int, int, int, int, int]]) -> tuple[bytes, ...]:
        if not keys:
            return ()
        for address, size, _slot, owner, span in keys:
            if size < 1 or size > 4096 or address < owner or address + size > owner + span:
                raise ValueError('catalog_read_outside_owner')
        if read_many is None or len(keys) == 1:
            return tuple(block(*key) for key in keys)
        out: list[bytes] = []
        offset = 0
        total_keys = len(keys)
        while offset < total_keys:
            group: list[tuple[int, int, int, int, int]] = []
            total_bytes = 0
            line_chars = 10  # len('read_batch')
            idx = offset
            while idx < total_keys and len(group) < 64:
                key = keys[idx]
                item_bytes = key[1]
                token_len = 1 + len(f'{key[0]:#x}:{item_bytes}:{key[2]:#x}:{key[3]:#x}:{key[4]:#x}')
                if group and (total_bytes + item_bytes > max_batch_bytes or line_chars + token_len > 3960):
                    break
                group.append(key)
                total_bytes += item_bytes
                line_chars += token_len
                idx += 1
            if len(group) == 1:
                out.append(block(*group[0]))
            else:
                raws = read_many(tuple(group))
                if len(raws) != len(group):
                    raise ValueError('catalog_short_read')
                for key, raw in zip(group, raws):
                    if len(raw) != key[1]:
                        raise ValueError('catalog_short_read')
                    out.append(raw)
            offset += len(group)
        return tuple(out)

    def string(node, owner_slot, *, name_fields_only=False):
        if not node:
            return None
        if name_fields_only:
            header = _namespace_uri_header(block, node, owner_slot)
            pointer, size, _ = header
        else:
            header = block(node, 40, owner_slot, node, 40)
            pointer = struct.unpack_from('<Q', header)[0]
            size = struct.unpack_from('<I', header, 32)[0]
        if size > max_name_bytes:
            raise ValueError('catalog_string_exceeds_limit')
        if not size:
            value = ''
        elif not pointer:
            raise ValueError('catalog_string_pointer_absent')
        else:
            value = block(pointer, size, node, pointer, size).decode('utf-8', errors='strict')
        rechecked = (_namespace_uri_header(block, node, owner_slot) if name_fields_only
                     else block(node, 40, owner_slot, node, 40))
        if rechecked != header:
            raise ValueError('catalog_string_header_changed')
        return value

    def batch_strings(specs: list[tuple[int, int, bool]]) -> dict[tuple[int, int, bool], str | None]:
        out_names: dict[tuple[int, int, bool], str | None] = {}
        unique_specs: list[tuple[int, int, bool]] = []
        seen_specs: set[tuple[int, int, bool]] = set()
        for spec in specs:
            node, _row_addr, _nfo = spec
            if not node:
                out_names[spec] = None
                continue
            if spec not in seen_specs:
                seen_specs.add(spec)
                unique_specs.append(spec)
        if not unique_specs:
            return out_names
        hdr_keys: list[tuple[int, int, int, int, int]] = []
        for node, owner_slot, name_fields_only in unique_specs:
            if name_fields_only:
                hdr_keys.append((node, 8, owner_slot, node, 40))
                hdr_keys.append((node + 0x20, 4, owner_slot, node, 40))
            else:
                hdr_keys.append((node, 40, owner_slot, node, 40))
        hdr_raws = batch_blocks(hdr_keys)
        parsed: list[tuple[tuple[int, int, bool], int, int]] = []
        pay_keys: list[tuple[int, int, int, int, int]] = []
        seen_pay: set[tuple[int, int, int, int, int]] = set()
        pos = 0
        for spec in unique_specs:
            node, _owner_slot, name_fields_only = spec
            if name_fields_only:
                pointer = struct.unpack('<Q', hdr_raws[pos])[0]
                size = struct.unpack('<I', hdr_raws[pos + 1])[0]
                pos += 2
            else:
                raw_hdr = hdr_raws[pos]
                pointer = struct.unpack_from('<Q', raw_hdr)[0]
                size = struct.unpack_from('<I', raw_hdr, 32)[0]
                pos += 1
            if size > max_name_bytes:
                raise ValueError('catalog_string_exceeds_limit')
            if size and not pointer:
                raise ValueError('catalog_string_pointer_absent')
            parsed.append((spec, pointer, size))
            if size:
                pkey = (pointer, size, node, pointer, size)
                if pkey not in seen_pay:
                    seen_pay.add(pkey)
                    pay_keys.append(pkey)
        pay_texts: dict[tuple[int, int, int, int, int], str] = {}
        if pay_keys:
            pay_raws = batch_blocks(pay_keys)
            for pkey, raw_str in zip(pay_keys, pay_raws):
                pay_texts[pkey] = raw_str.decode('utf-8', errors='strict')
        if batch_blocks(hdr_keys) != hdr_raws:
            raise ValueError('catalog_string_header_changed')
        for spec, pointer, size in parsed:
            out_names[spec] = '' if not size else pay_texts[(pointer, size, spec[0], pointer, size)]
        return out_names

    def field_value(row):
        kind, offset = row['storage_kind'], row['offset_or_index']
        sizes = {2: 32, 3: 8, 4: 8, 5: 1, 6: 4, 7: 4, 8: 8, 9: 8}
        if kind not in sizes:
            return {'state': 'uninterpreted', 'reason': 'not_a_supported_data_field'}
        if offset < 0 or offset + sizes[kind] > instance_span:
            raise ValueError('catalog_field_offset_outside_instance_span')
        raw = block(instance + offset, sizes[kind], instance_owner_slot, expected_instance_owner, owner_span)
        value = None
        if kind == 5:
            if raw[0] not in (0, 1):
                return {'state': 'unknown', 'raw_hex': raw.hex(), 'reason': 'noncanonical_boolean'}
            value = bool(raw[0])
        elif kind == 6:
            value = struct.unpack('<i', raw)[0]
        elif kind == 7:
            value = struct.unpack('<I', raw)[0]
        elif kind == 8:
            value = struct.unpack('<d', raw)[0]
            if not math.isfinite(value):
                return {'state': 'unknown', 'raw_hex': raw.hex(), 'reason': 'nonfinite_number'}
        elif kind == 9:
            value = string(struct.unpack('<Q', raw)[0], instance + offset)
        elif kind == 4:
            value = hex(struct.unpack('<Q', raw)[0])
        elif kind == 3:
            reference = struct.unpack('<Q', raw)[0]
            return {'state': 'uninterpreted', 'raw_hex': raw.hex(),
                    'reference_address': hex(reference & ~3), 'tag_bits': reference & 3,
                    'reason': 'reference_target_semantics_not_decoded'}
        else:
            return {'state': 'uninterpreted', 'raw_hex': raw.hex(), 'reason': 'boxed_value_not_decoded'}
        return {'state': 'candidate', 'value': value, 'raw_hex': raw.hex()}

    trait_pointer = block(instance + 0x28, 8, instance_owner_slot, expected_instance_owner, owner_span)
    if struct.unpack('<Q', trait_pointer)[0] != traits:
        raise ValueError('instance_traits_changed')
    container, anchor, owner, span = traits + 0x28, instance + 0x28, traits, 0x48
    containers, seen, total, checks = [], set(), 0, []
    while container:
        if container in seen:
            raise ValueError('slot_container_cycle')
        if len(containers) >= max_depth:
            raise ValueError('slot_container_depth_exceeded')
        seen.add(container)
        header = block(container, 32, anchor, owner, span)
        base_index, parent, rows_address, count = struct.unpack('<4Q', header)
        if count > max_slots - total or base_index > 1000000:
            raise ValueError('slot_count_exceeds_limit')
        if count and not rows_address:
            raise ValueError('slot_array_absent')
        total += count

        def read_rows():
            if not count:
                return b''
            chunk_keys = tuple(
                (rows_address + offset, min(4096, count * 64 - offset), container + 16, rows_address, count * 64)
                for offset in range(0, count * 64, 4096)
            )
            return b''.join(batch_blocks(chunk_keys))

        raw_rows = read_rows()
        rows = decode_slot_rows(raw_rows, base_index)
        retained_rows = [
            row for row in rows
            if not (row['storage_kind'] >= 11 and (not include_methods or
                    (method_containers is not None and container not in method_containers)))
        ]
        retained = []
        if read_many is not None and retained_rows:
            row_specs: list[tuple[int, int, bool]] = []
            for row in retained_rows:
                row_address = rows_address + row['relative_index'] * 64
                node = row['name_node']
                name_fields_only = (
                    _slot_name_full_header_nodes is not None and not any(
                        node < method_node + 28 and method_node + 24 < node + 40
                        for method_node in _slot_name_full_header_nodes)
                )
                row_specs.append((node, row_address, name_fields_only))
            names_map = batch_strings(row_specs)
            for row, spec in zip(retained_rows, row_specs):
                row['row_address'] = hex(spec[1])
                row['name'] = names_map[spec]
                row['name_node'] = hex(row['name_node'])
                row['namespace_pointer'] = hex(row['namespace_pointer'])
                if read_values:
                    row['value'] = field_value(row)
                retained.append(row)
        else:
            for row in retained_rows:
                row_address = rows_address + row['relative_index'] * 64
                row['row_address'] = hex(row_address)
                node = row['name_node']
                row['name'] = string(node, row_address, name_fields_only=(
                    _slot_name_full_header_nodes is not None and not any(
                        node < method_node + 28 and method_node + 24 < node + 40
                        for method_node in _slot_name_full_header_nodes)))
                row['name_node'] = hex(row['name_node'])
                row['namespace_pointer'] = hex(row['namespace_pointer'])
                if read_values:
                    row['value'] = field_value(row)
                retained.append(row)
        if read_rows() != raw_rows:
            raise ValueError('slot_array_changed')
        containers.append({'address': hex(container), 'base_index': base_index,
                           'parent_container': hex(parent), 'slot_array': hex(rows_address),
                           'own_count': count, 'retained_count': len(retained),
                           'raw_rows_sha256': hashlib.sha256(raw_rows).hexdigest(), 'slots': retained})
        checks.append((container, 32, anchor, owner, span, header))
        anchor, owner, span, container = container + 8, parent, 32, parent
    if checks:
        check_raws = batch_blocks(tuple(entry[:5] for entry in checks))
        for raw, entry in zip(check_raws, checks):
            if raw != entry[5]:
                raise ValueError('slot_container_changed')
    if block(instance + 0x28, 8, instance_owner_slot, expected_instance_owner, owner_span) != trait_pointer:
        raise ValueError('instance_traits_changed')
    return {'schema': 1, 'build_id': build_id, 'source': 'native_research',
            'kind': 'as3_slot_catalog', 'instance': hex(instance), 'traits': hex(traits),
            'containers': containers, 'total_slots': total, 'runtime_semantics': None,
            'product_eligible': False, 'object_lifetime': 'unproven', 'atomic_snapshot': False}
