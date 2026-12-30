"""Read-only Scaleform display tree, text, and AS3 menu packet readers."""
from __future__ import annotations

from collections import deque
import struct

from native.hubs.scaleform.as3_catalog import catalog_slots, decode_slot_rows, qualified_class_name, u64
from native.collector.packet_session import number
from native.hubs.scaleform.constants import (
    FIELD_TYPES,
    HEAD_FIELDS,
    TEXT_BRIDGE_VTABLE,
    TEXT_INSTANCE_VTABLE,
    VECTOR_OBJECT_VTABLE,
    VECTOR_STORAGE_VTABLE,
    VT,
    resolve_scaleform_profile,
)


class MenuPacket:
    def __init__(self, reads, module_base, hints):
        self.io, self.base, self.limits = reads, module_base, reads.limits
        self.hints, self.nodes, self.catalogs = set(hints), {}, {}
        self.catalog_shapes, self.classes = {}, {}
        self.diagnostics = []

    def typed(self, address, slot, span, kind):
        if not address:
            raise ValueError(f'{kind}_null')
        raw = self.io.read(address, 8, slot, address, span)
        if u64(raw) != self.base + VT[kind]:
            raise ValueError(f'{kind}_vtable_unverified')

    def pointer(self, owner, offset, slot, span):
        value = u64(self.io.read(owner + offset, 8, slot, owner, span))
        if not value or value & 7:
            raise ValueError(f'null_or_unaligned_pointer:{hex(owner + offset)}')
        return value

    def chain(self, activity):
        fields = self.io.object_fields(activity, VT['activity'], HEAD_FIELDS)
        if (u64(fields[(0x80, 8)]) != self.base + VT['activity_80'] or
                u64(fields[(0xa8, 8)]) != self.base + VT['activity_a8']):
            raise ValueError('activity_secondary_vtable_mismatch')
        latch = fields[(0x79, 1)][0]
        if latch not in (0, 1):
            raise ValueError('activity_latch_noncanonical')
        wrapper, handle = u64(fields[(0x70, 8)]), u64(fields[(0x190, 8)])
        self.typed(wrapper, activity + 0x70, 0x30, 'wrapper')
        resource = self.pointer(wrapper, 0x28, activity + 0x70, 0x30)
        self.typed(handle, activity + 0x190, 0x18, 'handle')
        if self.pointer(handle, 8, activity + 0x190, 0x18) != resource:
            raise ValueError('wrapper_handle_resource_disagree')
        self.typed(resource, wrapper + 0x28, 0x3b0, 'resource')
        holder = self.pointer(resource, 0x3a8, wrapper + 0x28, 0x3b0)
        self.typed(holder, resource + 0x3a8, 0x20, 'holder')
        movie = self.pointer(holder, 0x18, resource + 0x3a8, 0x20)
        self.typed(movie, holder + 0x18, 0x20, 'movie')
        script_root = self.pointer(movie, 0x18, holder + 0x18, 0x20)
        self.typed(script_root, movie + 0x18, 0x1a0, 'script_root')
        if self.pointer(script_root, 0x10, movie + 0x18, 0x1a0) != movie:
            raise ValueError('script_root_movie_backlink_mismatch')
        stage = self.pointer(script_root, 0x198, movie + 0x18, 0x1a0)
        stage_vtable = u64(self.io.read(stage, 8, script_root + 0x198, stage, 0x118))
        display = self.pointer(stage, 0x110, script_root + 0x198, 0x118)
        self.typed(display, stage + 0x110, 0xe8, 'container')
        if self.pointer(display, 0x38, stage + 0x110, 0xe8) != stage:
            raise ValueError('root_stage_backlink_mismatch')
        return {'activity': hex(activity), 'activation_latch_candidate': bool(latch),
                'wrapper': hex(wrapper), 'handle': hex(handle), 'resource': hex(resource),
                'holder': hex(holder), 'movie': hex(movie), 'script_root': hex(script_root),
                'stage': hex(stage), 'stage_vtable_rva': hex(stage_vtable - self.base),
                'root': hex(display), 'root_owner_slot': hex(stage + 0x110),
                'stage_visibility': None, 'active_view_verified': False,
                'activity_manager_ownership': 'unproven'}

    def string(self, address, slot):
        if not address:
            return None
        header = self.io.read(address, 40, slot, address, 40)
        pointer, count = u64(header), struct.unpack_from('<I', header, 32)[0]
        if count > self.limits.max_string_bytes or (count and not pointer):
            raise ValueError('name_string_invalid')
        return self.io.read(pointer, count, address, pointer, count).decode('utf-8', 'strict') if count else ''

    def _can_batch(self):
        return (
            callable(getattr(self.io, 'read_many', None))
            and getattr(getattr(self.io, 'session', None), 'supports_read_batch', False) is True
        )

    def node(self, address, slot, parent, path):
        if address in self.nodes:
            known = self.nodes[address]
            if known['owner_slot'] != slot or known['parent'] != parent:
                raise ValueError('display_reused_or_cycle')
            return known
        if len(self.nodes) >= self.limits.max_nodes or len(path) > self.limits.max_depth:
            raise ValueError('scene_discovery_budget_exceeded')
        vtable = u64(self.io.read(address, 8, slot, address, 0xe8)) - self.base
        node = {'address': address, 'owner_slot': slot, 'parent': parent, 'path': path,
                'vtable_rva': vtable, 'kind': 'unknown', 'name': None, 'own_visible': None}
        self.nodes[address] = node
        if vtable not in (VT['container'], VT['text']):
            self.diagnostics.append({'code': 'uninterpreted_display_type', 'display': hex(address), 'vtable_rva': hex(vtable)})
            return node
        node['kind'] = 'container' if vtable == VT['container'] else 'text'
        if self._can_batch():
            parent_raw, flags_raw, extra_raw = self.io.read_many((
                (address + 0x38, 8, slot, address, 0xe8),
                (address + 0x6a, 4, slot, address, 0xe8),
                (address + 0x70, 8, slot, address, 0xe8),
            ))
            actual_parent = u64(parent_raw)
            if actual_parent != parent:
                raise ValueError('display_parent_backlink_mismatch')
            node['own_visible'] = bool(int.from_bytes(flags_raw[:2], 'little') & 0x4000)
            node['bridge_index'] = flags_raw[3]
            extra = u64(extra_raw)
        else:
            actual_parent = u64(self.io.read(address + 0x38, 8, slot, address, 0xe8))
            if actual_parent != parent:
                raise ValueError('display_parent_backlink_mismatch')
            flags_raw = self.io.read(address + 0x6a, 4, slot, address, 0xe8)
            node['own_visible'] = bool(int.from_bytes(flags_raw[:2], 'little') & 0x4000)
            node['bridge_index'] = flags_raw[3]
            extra = u64(self.io.read(address + 0x70, 8, slot, address, 0xe8))
        if extra:
            name_node = u64(self.io.read(extra + 0x10, 8, address + 0x70, extra, 0x18))
            node['name'] = self.string(name_node, extra + 0x10)
        return node

    def children(self, node):
        if node['kind'] != 'container':
            return []
        if 'children' in node:
            return node['children']
        address, slot = node['address'], node['owner_slot']
        array, count = struct.unpack('<2Q', self.io.read(address + 0xd8, 16, slot, address, 0xe8))
        if count > self.limits.max_children or (count and not array):
            raise ValueError('child_array_invalid_or_exceeds_limit')
        raw = self.io.read(array, count * 16, address + 0xd8, array, count * 16) if count else b''
        child_path = node['path'] + [address]
        if count >= 2 and self._can_batch():
            specs = []
            new_specs = []
            seen_new = set()
            for index in range(count):
                child = u64(raw, index * 16)
                if not child or child & 7 or child == address or child in node['path']:
                    raise ValueError('child_pointer_invalid_or_cycle')
                cslot = array + index * 16
                if child in self.nodes:
                    known = self.nodes[child]
                    if known['owner_slot'] != cslot or known['parent'] != address:
                        raise ValueError('display_reused_or_cycle')
                else:
                    if child in seen_new:
                        raise ValueError('display_reused_or_cycle')
                    if len(self.nodes) + len(seen_new) >= self.limits.max_nodes or len(child_path) > self.limits.max_depth:
                        raise ValueError('scene_discovery_budget_exceeded')
                    seen_new.add(child)
                    new_specs.append((child, cslot))
                specs.append((child, cslot))
            if len(new_specs) >= 2:
                # Wave 1: vtables for all new children. Stage in pending_nodes until Wave 5 succeeds.
                vt_raws = self.io.read_many([(c, 8, s, c, 0xe8) for c, s in new_specs])
                pending_nodes = {}
                pending_diagnostics = []
                known_specs = []
                for (c, s), vt_raw in zip(new_specs, vt_raws):
                    vtable = u64(vt_raw) - self.base
                    child_node = {'address': c, 'owner_slot': s, 'parent': address, 'path': child_path,
                                  'vtable_rva': vtable, 'kind': 'unknown', 'name': None, 'own_visible': None}
                    pending_nodes[c] = child_node
                    if vtable not in (VT['container'], VT['text']):
                        pending_diagnostics.append({'code': 'uninterpreted_display_type',
                                                    'display': hex(c), 'vtable_rva': hex(vtable)})
                    else:
                        child_node['kind'] = 'container' if vtable == VT['container'] else 'text'
                        known_specs.append((c, s))
                # Wave 2: parent backlink, flags (+0x6a, 4 bytes), and extra pointer (+0x70).
                if known_specs:
                    field_keys = []
                    for c, s in known_specs:
                        field_keys.append((c + 0x38, 8, s, c, 0xe8))
                        field_keys.append((c + 0x6a, 4, s, c, 0xe8))
                        field_keys.append((c + 0x70, 8, s, c, 0xe8))
                    field_raws = self.io.read_many(field_keys)
                    extra_specs = []
                    for i, (c, _s) in enumerate(known_specs):
                        actual_parent = u64(field_raws[i * 3])
                        if actual_parent != address:
                            raise ValueError('display_parent_backlink_mismatch')
                        flags_raw = field_raws[i * 3 + 1]
                        child_node = pending_nodes[c]
                        child_node['own_visible'] = bool(int.from_bytes(flags_raw[:2], 'little') & 0x4000)
                        child_node['bridge_index'] = flags_raw[3]
                        extra = u64(field_raws[i * 3 + 2])
                        if extra:
                            extra_specs.append((c, extra))
                    # Wave 3: extra + 0x10 -> name_node.
                    if extra_specs:
                        nn_raws = self.io.read_many([(extra + 0x10, 8, c + 0x70, extra, 0x18)
                                                     for c, extra in extra_specs])
                        name_specs = []
                        for (c, extra), nn_raw in zip(extra_specs, nn_raws):
                            nn = u64(nn_raw)
                            if nn:
                                name_specs.append((c, extra, nn))
                        # Wave 4: string headers (40 bytes).
                        if name_specs:
                            hdr_raws = self.io.read_many([(nn, 40, extra + 0x10, nn, 40)
                                                          for c, extra, nn in name_specs])
                            str_specs = []
                            for (c, _extra, nn), hdr in zip(name_specs, hdr_raws):
                                ptr, cnt = u64(hdr), struct.unpack_from('<I', hdr, 32)[0]
                                if cnt > self.limits.max_string_bytes or (cnt and not ptr):
                                    raise ValueError('name_string_invalid')
                                if cnt:
                                    str_specs.append((c, nn, ptr, cnt))
                                else:
                                    pending_nodes[c]['name'] = ''
                            # Wave 5: UTF-8 string payloads.
                            if str_specs:
                                str_raws = self.io.read_many([(ptr, cnt, nn, ptr, cnt)
                                                              for c, nn, ptr, cnt in str_specs])
                                for (c, _nn, _ptr, _cnt), sraw in zip(str_specs, str_raws):
                                    pending_nodes[c]['name'] = sraw.decode('utf-8', 'strict')
                self.nodes.update(pending_nodes)
                if pending_diagnostics:
                    self.diagnostics.extend(pending_diagnostics)
                children = [self.nodes[c] for c, _s in specs]
                node['children'] = children
                return children
        children = []
        for index in range(count):
            child = u64(raw, index * 16)
            if not child or child & 7 or child == address or child in node['path']:
                raise ValueError('child_pointer_invalid_or_cycle')
            children.append(self.node(child, array + index * 16, address, child_path))
        node['children'] = children
        return children

    def find(self, root, target, prune=()):
        queue = deque([root])
        while queue:
            frontier = [queue.popleft() for _ in range(len(queue))]
            found = [node for node in frontier if node['name'] == target]
            if found:
                if len(found) != 1:
                    raise ValueError(f'named_path_missing_or_ambiguous:{target}:{len(found)}')
                # This bounds discovery. Deeper cached copies may still exist;
                # this is not proof that the first named view is foreground.
                return found[0]
            for node in frontier:
                if node['name'] not in prune:
                    queue.extend(self.children(node))
        raise ValueError(f'named_path_missing_or_ambiguous:{target}:0')

    def labels(self, navigation):
        queue, labels = deque([navigation]), []
        while queue:
            node = queue.popleft()
            if node['name'] == 'subLabelFieldContainer':
                # Its visibility is a negative-control observation, not a label.
                continue
            if node['name'] == 'labelFieldContainer':
                label = self.find(node, 'labelField')
                if label['kind'] != 'text':
                    raise ValueError('label_type_unverified')
                labels.append(label)
                continue
            queue.extend(self.children(node))
        if not labels:
            raise ValueError('navigation_has_no_label_candidates')
        return labels

    def bridge(self, node):
        if node['kind'] != 'container':
            return None
        address, slot = node['address'], node['owner_slot']
        cached_idx = node.get('bridge_index')
        index = cached_idx if type(cached_idx) is int else self.io.read(address + 0x6d, 1, slot, address, 0x500)[0]
        if not index:
            return None
        interface = address + 4 * index
        raw = self.io.read(interface, 32, slot, address, 0x500)
        if u64(raw) != self.base + VT['movieclip_bridge']:
            return None
        if u64(raw, 24) != address:
            raise ValueError('as3_bridge_native_backlink_mismatch')
        weak, strong = u64(raw, 8), u64(raw, 16)
        instance = strong or weak
        if not instance:
            return None
        if instance & 7:
            raise ValueError('tagged_or_unaligned_as3_owner_not_supported')
        owner_slot = interface + (16 if strong else 8)
        if self._can_batch():
            vt_raw, traits_raw, backlink_raw = self.io.read_many((
                (instance, 8, owner_slot, instance, 0x90),
                (instance + 0x28, 8, owner_slot, instance, 0x90),
                (instance + 0x88, 8, owner_slot, instance, 0x90),
            ))
            instance_vtable = u64(vt_raw) - self.base
            if instance_vtable not in (0x04ec3fe0, 0x04ec3e78):
                raise ValueError('as3_instance_type_unverified')
            traits = u64(traits_raw)
            if u64(backlink_raw) != address:
                raise ValueError('as3_instance_native_backlink_mismatch')
        else:
            instance_vtable = u64(self.io.read(instance, 8, owner_slot, instance, 0x90)) - self.base
            if instance_vtable not in (0x04ec3fe0, 0x04ec3e78):
                raise ValueError('as3_instance_type_unverified')
            traits = u64(self.io.read(instance + 0x28, 8, owner_slot, instance, 0x90))
            if u64(self.io.read(instance + 0x88, 8, owner_slot, instance, 0x90)) != address:
                raise ValueError('as3_instance_native_backlink_mismatch')
        if not traits:
            raise ValueError('as3_traits_absent')
        if traits not in self.catalogs:
            depth = self.check_slot_chain(traits, instance + 0x28)
            traits_vtable = u64(self.io.read(traits, 8, instance + 0x28, traits, 0xe8)) - self.base
            self.classes[traits] = {'qualified_name': None, 'vtable_rva': hex(traits_vtable),
                                    'reason': 'qualified_name_layout_unverified_for_traits_type'}
            _bid = getattr(getattr(self.io, 'session', None), 'build_id', None)
            _profile = resolve_scaleform_profile(_bid)
            if _profile is None:
                raise ValueError('unsupported_build')
            if traits_vtable == _profile.as3_traits_vtable:
                self.classes[traits] = qualified_class_name(self.io.read, build_id=_bid,
                    module_base=self.base, traits=traits, traits_owner_slot=instance + 0x28)
            self.catalogs[traits] = catalog_slots(self.io.read, build_id=_bid, instance=instance,
                instance_owner_slot=owner_slot, traits=traits, read_values=False, max_depth=depth)
        named = {}
        for container in self.catalogs[traits]['containers']:
            for field in container['slots']:
                name = field.get('name')
                if name not in FIELD_TYPES:
                    continue
                if name in named or field['storage'] != FIELD_TYPES[name]:
                    raise ValueError('named_field_ambiguous_or_wrong_storage')
                offset = field['offset_or_index']
                size = 1 if field['storage'] == 'boolean' else 4
                if offset < 0x90 or offset + size > 65536:
                    raise ValueError('named_field_offset_out_of_range')
                raw = self.io.read(instance + offset, size, owner_slot, instance, offset + size)
                value = int.from_bytes(raw, 'little', signed=size == 4)
                if size == 1 and value not in (0, 1):
                    raise ValueError('named_field_noncanonical_boolean')
                named[name] = {'offset': hex(offset), 'type': field['storage'],
                               'value': bool(value) if size == 1 else value,
                               'row_address': field['row_address']}
        if '_isFocused' not in named:
            return None
        return {'display': hex(address), 'owner_slot': hex(slot),
                'as3': hex(instance), 'as3_owner_slot': hex(owner_slot),
                'traits': hex(traits), 'fields': named, 'class': self.classes[traits]}

    def check_slot_chain(self, traits, traits_owner_slot):
        """Bound and validate the current inheritance shape before interpreting rows.

        A closed real capture on 2026-11-03 contains a 13-container skin chain:
        base/count 186/7 ... 3/10 -> 0/3. Every parent's base+own count equals
        its child's inherited base. The previous default 12 stopped one short.
        Sixteen is a local hard ceiling, not a retry that keeps growing it.
        """
        container, slot, owner, span = traits + 0x28, traits_owner_slot, traits, 0x48
        seen, child_base, total = set(), None, 0
        shape = {'containers': [], 'complete': False, 'slot_index_continuity': False}
        self.catalog_shapes[traits] = shape
        while container:
            if container in seen:
                raise ValueError('slot_container_cycle')
            if len(seen) >= self.limits.max_trait_depth:
                raise ValueError('slot_chain_depth_exceeds_16')
            seen.add(container)
            base, parent, array, count = struct.unpack('<4Q', self.io.read(container, 32, slot, owner, span))
            shape['containers'].append({'address': hex(container), 'base_index': base,
                                        'parent': hex(parent), 'slot_array': hex(array), 'own_count': count})
            total += count
            if base > 1000000 or total > 1024 or (count and not array):
                raise ValueError('slot_chain_count_or_array_invalid')
            if child_base is not None and base + count != child_base:
                raise ValueError('slot_inherited_index_discontinuity')
            if not parent and base != 0:
                raise ValueError('slot_terminal_base_not_zero')
            child_base = base
            slot, owner, span, container = container + 8, parent, 32, parent
        shape.update({'complete': True, 'slot_index_continuity': True, 'depth': len(seen), 'total_slots': total})
        return len(seen)

    def text(self, node):
        address, slot = node['address'], node['owner_slot']
        view = self.pointer(address, 0xe0, slot, 0xe8)
        doc = self.pointer(view, 0x10, address + 0xe0, 0x18)
        array, count = struct.unpack('<2Q', self.io.read(doc + 0x18, 16, view + 0x10, doc, 0x28))
        if count > self.limits.max_paragraphs or (count and not array):
            raise ValueError('paragraph_array_invalid')
        raw = self.io.read(array, count * 8, doc + 0x18, array, count * 8) if count else b''
        if count >= 2 and self._can_batch():
            paragraphs = [u64(raw, index * 8) for index in range(count)]
            hdr_raws = self.io.read_many([
                (p, 16, array + index * 8, p, 16) for index, p in enumerate(paragraphs)
            ])
            total = 0
            unit_specs = []
            text_keys = []
            for p, hdr in zip(paragraphs, hdr_raws):
                pointer, units = struct.unpack('<2Q', hdr)
                total += units
                if total > self.limits.max_text_units or (units and not pointer):
                    raise ValueError('text_size_invalid')
                unit_specs.append((p, pointer, units))
                if units:
                    text_keys.append((pointer, units * 2, p, pointer, units * 2))
            text_raws = iter(self.io.read_many(text_keys)) if text_keys else iter(())
            parts = []
            for _p, _pointer, units in unit_specs:
                text = next(text_raws).decode('utf-16-le', 'strict') if units else ''
                parts.append(text[:-1] if text.endswith('\0') else text)
            return ''.join(parts)
        parts, total = [], 0
        for index in range(count):
            paragraph = u64(raw, index * 8)
            pointer, units = struct.unpack('<2Q', self.io.read(paragraph, 16, array + index * 8, paragraph, 16))
            total += units
            if total > self.limits.max_text_units or (units and not pointer):
                raise ValueError('text_size_invalid')
            text = self.io.read(pointer, units * 2, paragraph, pointer, units * 2).decode('utf-16-le', 'strict') if units else ''
            parts.append(text[:-1] if text.endswith('\0') else text)
        return ''.join(parts)

    def describe_path(self, node):
        path = [self.nodes[address] for address in node['path']] + [node]
        return [{'display': hex(item['address']), 'owner_slot': hex(item['owner_slot']),
                 'name': item['name'], 'own_visible': item['own_visible'],
                 'vtable_rva': hex(item['vtable_rva'])} for item in path]



class HelpPacket:
    # Verify current Traits/container/row/name/type bindings against the packet catalog.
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

    def __init__(self, plan, io, base):
        self.plan, self.io, self.base = plan, io, base
        self.menu = MenuPacket(io, base, [])
        self.bindings, self.classes, self.nodes, self.parent_paths = {}, {}, {}, {}

    def _can_batch(self):
        return (
            callable(getattr(self.io, 'read_many', None))
            and getattr(getattr(self.io, 'session', None), 'supports_read_batch', False) is True
        )

    def display(self, address, owner_slot, *, expected_type=None):
        if not address or address & 7:
            raise ValueError('display_reference_null_or_tagged')
        vt = u64(self.io.read(address, 8, owner_slot, address, 0xe8)) - self.base
        if vt not in (VT['container'], VT['text']) or expected_type is not None and vt != expected_type:
            raise ValueError('display_type_unverified')
        if self._can_batch():
            parent_raw, flags = self.io.read_many((
                (address + 0x38, 8, owner_slot, address, 0xe8),
                (address + 0x6a, 4, owner_slot, address, 0xe8),
            ))
            parent = u64(parent_raw)
        else:
            parent = u64(self.io.read(address + 0x38, 8, owner_slot, address, 0xe8))
            flags = self.io.read(address + 0x6a, 4, owner_slot, address, 0xe8)
        node = {'address': address, 'owner_slot': owner_slot, 'vtable_rva': vt,
                'parent': parent, 'own_visible': bool(int.from_bytes(flags[:2], 'little') & 0x4000),
                'bridge_index': flags[3], 'kind': 'text' if vt == VT['text'] else 'container'}
        if address in self.nodes:
            old = self.nodes[address]
            if any(old[key] != node[key] for key in ('vtable_rva', 'parent', 'own_visible', 'bridge_index')):
                raise ValueError('display_changed_between_owner_paths')
        else:
            self.nodes[address] = node
        return node

    def from_display(self, address, owner_slot, *, expected=None, wanted_class=None):
        node = self.display(address, owner_slot, expected_type=VT['container'])
        index = node['bridge_index']
        if not index:
            raise ValueError('display_has_no_as3_bridge')
        interface = address + index * 4
        raw = self.io.read(interface, 32, owner_slot, address, 0x500)
        s = u64(raw, 16) or u64(raw, 8)
        slot = interface + (16 if u64(raw, 16) else 8)
        if (u64(raw) != self.base + VT['movieclip_bridge'] or u64(raw, 24) != address or not s or s & 7):
            raise ValueError('display_as3_bridge_unverified')
        return self.instance(s, slot, expected=expected, wanted_class=wanted_class,
                             expected_display=address, _verified_node=node)

    def instance(self, s, owner_slot, *, expected=None, wanted_class=None, expected_display=None, text=False,
                 _verified_node=None):
        if not s or s & 7:
            raise ValueError('as3_reference_null_or_tagged')
        permitted = (TEXT_INSTANCE_VTABLE,) if text else (0x04ec3fe0, 0x04ec3e78)
        vt = u64(self.io.read(s, 8, owner_slot, s, 0x90)) - self.base
        if vt not in permitted:
            raise ValueError('as3_instance_type_unverified')
        if self._can_batch():
            traits_raw, d_raw = self.io.read_many((
                (s + 0x28, 8, owner_slot, s, 0x90),
                (s + 0x88, 8, owner_slot, s, 0x90),
            ))
            traits = u64(traits_raw)
            d = u64(d_raw)
        else:
            traits = u64(self.io.read(s + 0x28, 8, owner_slot, s, 0x90))
            d = u64(self.io.read(s + 0x88, 8, owner_slot, s, 0x90))
        if not traits or traits & 7:
            raise ValueError('as3_traits_reference_invalid')
        if expected is not None and any(number(expected[key]) != actual for key, actual in
                (('as3', s), ('traits', traits), ('display', d))):
            raise ValueError('current_as3_identity_differs_from_plan')
        if expected_display is not None and d != expected_display:
            raise ValueError('as3_display_backlink_changed')
        if _verified_node is not None and not text and d == _verified_node['address']:
            # from_display already verified d's container vtable, flags, and movieclip_bridge
            # pointing to s and back to d, and we just verified s + 0x88 == d.
            node = _verified_node
        else:
            node = self.display(d, s + 0x88, expected_type=VT['text'] if text else VT['container'])
            index = node['bridge_index']
            if not index:
                raise ValueError('as3_display_bridge_absent')
            bridge = self.io.read(d + index * 4, 32, s + 0x88, d, 0x500)
            wanted_bridge = TEXT_BRIDGE_VTABLE if text else VT['movieclip_bridge']
            if (u64(bridge) != self.base + wanted_bridge or u64(bridge, 24) != d or
                    (u64(bridge, 16) or u64(bridge, 8)) != s):
                raise ValueError('as3_display_bridge_backlink_mismatch')
        item = {'as3': s, 'owner_slot': owner_slot, 'traits': traits, 'display': d,
                'instance_vtable_rva': vt, 'own_visible': node['own_visible']}
        if wanted_class:
            if traits not in self.classes:
                _bid = getattr(getattr(self.io, 'session', None), 'build_id', None)
                self.classes[traits] = qualified_class_name(self.io.read, build_id=_bid,
                    module_base=self.base, traits=traits, traits_owner_slot=s + 0x28)
            if self.classes[traits]['qualified_name'] != wanted_class:
                raise ValueError('current_class_not_expected_help_type')
            item['class'] = self.classes[traits]['qualified_name']
        return item

    def value(self, item, name, kind):
        s, slot, traits = item['as3'], item['owner_slot'], item['traits']
        offset = self.binding(traits, s, name, kind)
        size = {'boolean': 1, 'int32': 4, 'reference_wrapper': 8}[kind]
        raw = self.io.read(s + offset, size, slot, s, offset + size)
        value = int.from_bytes(raw, 'little', signed=kind == 'int32')
        if kind == 'boolean':
            if value not in (0, 1):
                raise ValueError('help_noncanonical_boolean')
            return bool(value)
        if kind == 'reference_wrapper' and (not value or value & 3):
            raise ValueError('help_reference_absent_or_tagged')
        return value

    def reference(self, item, name, *, expected=None, wanted_class=None, text=False):
        child = self.value(item, name, 'reference_wrapper')
        slot = item['as3'] + self.binding(item['traits'], item['as3'], name, 'reference_wrapper')
        return self.instance(child, slot, expected=expected, wanted_class=wanted_class, text=text)

    def children(self, node, *, maximum=256):
        if node['vtable_rva'] != VT['container']:
            raise ValueError('child_membership_owner_not_container')
        d, slot = node['address'], node['owner_slot']
        array, count = struct.unpack('<2Q', self.io.read(d + 0xd8, 16, slot, d, 0xe8))
        if count > maximum or count and (not array or array & 7):
            raise ValueError('current_child_array_invalid_or_too_large')
        raw = self.io.read(array, count * 16, d + 0xd8, array, count * 16) if count else b''
        values = [u64(raw, i * 16) for i in range(count)]
        if any(not child or child & 7 for child in values) or len(set(values)) != len(values):
            raise ValueError('current_child_array_null_tagged_or_duplicate')
        return [(child, array + i * 16) for i, child in enumerate(values)]

    def logical_renderers(self, menu, renderer, *, wanted_class='components::HMenuGlowButton'):
        """Join the current logical Vector to independent display membership.

        Build-locked native getter 0x00437e00 bounds index by P+0x60 and
        copies the 32-byte Value at [P+0x58] + index*32. It is never called.
        Display child order is rendering order and is not a logical index.
        """
        pointer = self.value(menu, '_visibleItemRenderers', 'reference_wrapper')
        owner_slot = menu['as3'] + self.binding(menu['traits'], menu['as3'],
                                               '_visibleItemRenderers', 'reference_wrapper')
        if pointer & 7:
            raise ValueError('hmenu_renderer_vector_pointer_unaligned')
        vt = u64(self.io.read(pointer, 8, owner_slot, pointer, 0x78)) - self.base
        storage_vt = u64(self.io.read(pointer + 0x40, 8, owner_slot, pointer, 0x78)) - self.base
        if vt != VECTOR_OBJECT_VTABLE or storage_vt != VECTOR_STORAGE_VTABLE:
            raise ValueError('hmenu_renderer_vector_type_unverified')
        # Other consumers use the full qword length; reject a nonzero upper
        # dword rather than silently truncating an unsupported representation.
        data, count = struct.unpack('<2Q', self.io.read(pointer + 0x58, 16, owner_slot, pointer, 0x78))
        if not 1 <= count <= 32 or not data or data & 7:
            raise ValueError('hmenu_renderer_vector_data_or_count_invalid')
        raw = self.io.read(data, count * 32, pointer + 0x58, data, count * 32)
        children = self.children(self.nodes[renderer['display']], maximum=32)
        if len(children) < count:
            raise ValueError('hmenu_logical_and_display_renderer_count_disagree')
        members = {d: (slot, index) for index, (d, slot) in enumerate(children)}
        if len(members) != len(children):
            raise ValueError('hmenu_display_renderer_membership_duplicated')
        rows, seen_instances, seen_displays, elements = [], set(), set(), []
        for index in range(count):
            value = raw[index * 32:(index + 1) * 32]
            flags, s = int.from_bytes(value[:4], 'little'), u64(value, 0x10)
            # Value kind 0xc has an AS3 instance payload at +0x10. A weak
            # Value (bit 0x200) requires a different lifetime path, unsupported.
            if flags & 0x1f != 0xc or flags & 0x200 or not s or s & 7:
                raise ValueError('hmenu_renderer_vector_value_not_strong_instance')
            if s in seen_instances:
                raise ValueError('hmenu_renderer_vector_duplicate_instance')
            seen_instances.add(s)
            row = self.instance(s, data + index * 32 + 0x10,
                                wanted_class=wanted_class)
            d = row['display']
            if d not in members or d in seen_displays:
                raise ValueError('hmenu_logical_renderer_not_unique_current_display_member')
            seen_displays.add(d)
            slot, display_index = members[d]
            node = self.display(d, slot, expected_type=VT['container'])
            if node['parent'] != renderer['display']:
                raise ValueError('renderer_parent_backlink_changed')
            rows.append((row, slot, display_index))
            elements.append({'index_zero_based': index, 'value_address': hex(data + index * 32),
                'flags': hex(flags), 'as3': hex(s), 'display': hex(d),
                'display_child_index': display_index, 'display_owner_slot': hex(slot)})
        # The current Controls page retains hidden display children which
        # are absent from the logical visible-renderer Vector. Only explicitly
        # hidden, same-parent leftovers are excluded; a visible unlisted child
        # makes the relationship ambiguous and is never silently discarded.
        excluded = []
        for d, (slot, display_index) in members.items():
            if d in seen_displays:
                continue
            node = self.display(d, slot, expected_type=VT['container'])
            if node['parent'] != renderer['display'] or node['own_visible'] is not False:
                raise ValueError('hmenu_unlisted_child_not_verified_hidden')
            excluded.append({'display': hex(d), 'owner_slot': hex(slot),
                             'display_child_index': display_index, 'own_visible': False,
                             'reason': 'absent_from_visible_vector_and_explicitly_hidden'})
        return rows, {'address': hex(pointer), 'owner_slot': hex(owner_slot),
            'vtable_rva': hex(vt), 'storage_vtable_rva': hex(storage_vt), 'data': hex(data),
            'count': count, 'order_source': 'current_visible_item_renderers_vector',
            'current_display_membership_verified': True, 'elements': elements,
            'excluded_hidden_display_children': excluded}

    def ascend(self, child, ancestor, *, required=None):
        """Read parent pointers and child-array membership, never child objects."""
        if (child, ancestor) in self.parent_paths:
            path = self.parent_paths[child, ancestor]
        else:
            path, seen, current = [], set(), self.nodes[child]
            while True:
                d = current['address']
                if d in seen or len(path) >= self.io.limits.max_depth:
                    raise ValueError('display_parent_cycle_or_depth_exceeded')
                seen.add(d)
                path.append(current)
                if d == ancestor:
                    break
                parent = current['parent']
                if not parent or parent == d:
                    raise ValueError('display_not_under_expected_current_owner')
                parent_node = self.display(parent, d + 0x38, expected_type=VT['container'])
                membership = [(value, slot) for value, slot in self.children(parent_node) if value == d]
                if len(membership) != 1:
                    raise ValueError('current_parent_child_membership_missing')
                # Authenticate the child through the actual current parent slot too.
                self.display(d, membership[0][1], expected_type=current['vtable_rva'])
                current = parent_node
            self.parent_paths[child, ancestor] = path
        if required is not None and required not in {node['address'] for node in path}:
            raise ValueError('label_is_not_under_its_current_skin')
        if not all(node['own_visible'] for node in path):
            raise ValueError('help_ancestor_hidden')
        return path

    @staticmethod
    def report_instance(item):
        return {key: hex(item[key]) for key in ('as3', 'owner_slot', 'traits', 'display')} | {
            'class': item.get('class'), 'own_visible': item['own_visible']}
