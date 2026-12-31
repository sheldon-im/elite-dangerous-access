"""Read-only fresh-packet Scaleform menu and traits discovery."""
from __future__ import annotations

from native.collector.batching import resolve_batch_limits
from native.hubs.scaleform.as3_catalog import catalog_slots, qualified_class_name
from native.collector.packet_session import number
from native.hubs.scaleform.menu_packet import HelpPacket
from native.hubs.scaleform.constants import TEXT_BRIDGE_VTABLE

ARTIFACT_NAMES = ('panel-summary.json', 'renderer-summary.json', 'skin-summary.json', 'catalogs.json')
TEXT_COLLECTION_CONTRACT = 'late_after_structure_recheck_v1'


class CurrentCatalogs:
    """Catalogs produced in this packet only; no source file or old process state."""

    def __init__(self):
        self.all_catalogs = []

    def catalog(self, traits):
        found = []
        for catalog in self.all_catalogs:
            for index, container in enumerate(catalog['containers']):
                if number(container['address']) == traits + 0x28:
                    found.append(catalog['containers'][index:])
        if not found or any(value != found[0] for value in found[1:]) or not 1 <= len(found[0]) <= 16:
            raise ValueError('plan_traits_catalog_missing_or_conflicting')
        return found[0]


class DiscoveryPacket(HelpPacket):
    def __init__(self, io, module_base):
        super().__init__(CurrentCatalogs(), io, module_base)
        self.instances, self.current_catalogs = {}, {}
        self.artifacts = {name: {} for name in ARTIFACT_NAMES}

    def instance(self, *args, **kwargs):
        result = super().instance(*args, **kwargs)
        self.instances[result['as3']] = result
        return result

    def class_name(self, item):
        t, s = item['traits'], item['as3']
        if t not in self.classes:
            _bid = getattr(getattr(self.io, 'session', None), 'build_id', None)
            self.classes[t] = qualified_class_name(self.io.read, build_id=_bid, module_base=self.base,
                                                   traits=t, traits_owner_slot=s + 0x28)
        return self.classes[t]['qualified_name']

    def ensure_catalog(self, traits, s):
        if traits in self.current_catalogs:
            return self.current_catalogs[traits]
        if s not in self.instances or self.instances[s]['traits'] != traits:
            raise ValueError('discovery_traits_has_no_current_instance_owner')
        item = self.instances[s]
        depth = self.menu.check_slot_chain(traits, s + 0x28)
        io = self.io
        read_many = getattr(io, 'read_many', None)
        check_abort = getattr(io, '_check_abort', None)
        if callable(read_many) and callable(check_abort):
            def _abortable_read_many(keys, _rm=read_many, _chk=check_abort):
                _chk()
                return _rm(keys)
            cap = getattr(read_many, 'max_batch_bytes', None)
            if type(cap) is not int or cap <= 0:
                sess = getattr(io, 'session', None)
                cap = resolve_batch_limits(sess)[1] if sess is not None else None
            if type(cap) is int and 0 < cap <= 262144:
                _abortable_read_many.max_batch_bytes = cap
            read_many_fn = _abortable_read_many
        else:
            read_many_fn = read_many if callable(read_many) else None
        _bid = getattr(getattr(io, 'session', None), 'build_id', None)
        catalog = catalog_slots(io.read, build_id=_bid, instance=s,
            instance_owner_slot=item['owner_slot'], traits=traits, max_depth=depth,
            max_slots=1024, read_values=False, read_many=read_many_fn,
            **self._catalog_options(traits))
        self.current_catalogs[traits] = catalog
        self.plan.all_catalogs.append(catalog)
        return catalog

    def _catalog_options(self, traits):
        return {}

    def binding(self, traits, s, name, kind):
        self.ensure_catalog(traits, s)
        return super().binding(traits, s, name, kind)

    def describe(self, item):
        result = {key: hex(item[key]) for key in ('as3', 'owner_slot', 'traits', 'display')}
        result['own_visible'] = item['own_visible']
        if item['traits'] in self.classes:
            result['class'] = self.classes[item['traits']]
        return result

    def field_result(self, item, name, kind, value):
        offset = self.binding(item['traits'], item['as3'], name, kind)
        matches = [row for group in self.current_catalogs[item['traits']]['containers']
                   for row in group['slots'] if row.get('name') == name]
        if len(matches) != 1:
            raise ValueError('discovery_field_binding_ambiguous')
        return {'offset': hex(offset), 'type': kind, 'value': value, 'row_address': matches[0]['row_address']}

    def defer_named_text(self, target, field, control, skin, text_item, name, root_path, *, read_body=True):
        text = self.describe(text_item)
        target[field + '_instance'] = text
        target[field + '_source'] = {
            'source': 'current_named_text_field_pending_late_body_read',
            'text_field': text,
            'named_path': [
                {'via': '_skin', 'instance': self.describe(skin), 'native_text_instance_verified': False,
                 'binding': self.field_result(control, '_skin', 'reference_wrapper', hex(skin['as3']))},
                {'via': name, 'instance': text, 'native_text_instance_verified': True,
                 'binding': self.field_result(skin, name, 'reference_wrapper', hex(text_item['as3']))},
            ],
            'display_path_to_root': root_path,
        }
        target[field + '_state'] = 'pending_late_text' if read_body else 'owned_field_pending_native_end'
        if read_body:
            self.io.pending_late_texts.append((self, text_item, target, field))

    @staticmethod
    def require_deferred_text(target, field, reason, *, allow_empty=False):
        value = target.get(field)
        if (target.get(field + '_state') != 'observed_text_pending_native_end'
                or not isinstance(value, str) or '\0' in value or (not allow_empty and not value)):
            raise ValueError(reason)

    def collect(self, activity):
        chain = self.menu.chain(activity)
        if chain['activation_latch_candidate'] is not True:
            raise ValueError('discovery_activity_activation_latch_false')
        return self.collect_current_chain(chain)

    def collect_current_chain(self, chain, *, defer_text=False):
        """Read a caller-verified current root; no Activity latch is inferred.

        All upstream Resource/Movie and registry ownership must be rechecked by
        the caller in the same packet before any result is accepted.
        """
        panel_out, renderer_out, skin_out, _ = (self.artifacts[name] for name in ARTIFACT_NAMES)
        panel_out['chain'] = skin_out['chain'] = chain
        root = self.from_display(number(chain['root']), number(chain['root_owner_slot']), wanted_class='MainMenuApp')
        panel_out['root_app'] = self.describe(root)
        if not self.value(root, 'isOpen', 'boolean') or self.value(root, 'isClosing', 'boolean'):
            raise ValueError('discovery_root_closed_or_closing')
        content = self.reference(root, 'content', wanted_class='components::Content')
        panel_out['content'] = self.describe(content)
        view = self.reference(content, 'viewContainer', wanted_class='core.components::VBox')
        panel_out['view_container'] = self.describe(view)
        inner = self.reference(view, '_content')
        panel_out['inner'] = self.describe(inner)
        for child, ancestor in ((content, root), (view, content), (inner, view)):
            self.ascend(child['display'], ancestor['display'])
        panels = self.children(self.nodes[inner['display']], maximum=32)
        if len(panels) != 1:
            raise ValueError('discovery_current_panel_not_unique')
        panel = self.from_display(*panels[0])
        panel_class = self.class_name(panel)
        self.ascend(panel['display'], inner['display'])
        panel_out['panels'] = [{**self.describe(panel), 'display_owner_slot': hex(panels[0][1])}]
        if panel_class not in ('components.panels::HMenuPanel', 'components.panels::HMenuPanelThin'):
            return {'chain': chain, 'status': 'unsupported_view', 'view_class': panel_class}

        menu = self.reference(panel, 'menu', wanted_class='core.components::HMenu')
        self.ascend(menu['display'], panel['display'])
        menu_values = {name: self.value(menu, name, 'boolean') for name in ('_isFocused', '_isChildFocused', '_enabled')}
        menu_values['_focusedIndex'] = self.value(menu, '_focusedIndex', 'int32')
        if menu_values['_isFocused'] or not menu_values['_isChildFocused']:
            raise ValueError('discovery_hmenu_child_focus_not_current')
        renderer = self.reference(menu, '_itemRendererContainer')
        self.ascend(renderer['display'], menu['display'])
        rows, logical_vector = self.logical_renderers(menu, renderer)
        count, index = len(rows), menu_values['_focusedIndex']
        if not 0 <= index < count:
            raise ValueError('discovery_focused_index_outside_current_count')
        renderer_out.update({'nodes': [
            {**self.describe(panel), 'values': {'menu': hex(menu['as3'])}},
            {**self.describe(menu), 'values': menu_values}],
            'scope': 'current_help_direct_renderer_skin_primary_labels',
            'controls': [], 'texts': [], 'current_renderer_count': count,
            'logical_renderer_vector': logical_vector,
            'focused_index_zero_based': index,
            'discovered_nodes': [{**self.nodes[renderer['display']], 'owner_slot': renderer['as3'] + 0x88, 'path': []}]})
        skin_out['controls'] = []
        seen, focused, row_traits, skin_traits = set(), [], set(), set()
        for position, (row, display_slot, display_index) in enumerate(rows):
            display = row['display']
            if row['as3'] in seen or self.nodes[display]['parent'] != renderer['display']:
                raise ValueError('discovery_renderer_duplicate_or_parent_changed')
            seen.add(row['as3'])
            row_traits.add(row['traits'])
            self.ascend(display, renderer['display'])
            values = {name: self.value(row, name, 'boolean') for name in ('_isFocused', '_enabled', '_selectable')}
            if values['_isFocused']:
                focused.append(position)
            skin = self.reference(row, '_skin', wanted_class='skins::HMenuGlowButtonSkin')
            skin_traits.add(skin['traits'])
            self.ascend(skin['display'], display)
            label = self.reference(skin, 'labelField', text=True)
            path = self.ascend(label['display'], display, required=skin['display'])
            text = None if defer_text else self.menu.text(self.nodes[label['display']])
            if not defer_text and (not text or '\0' in text):
                raise ValueError('discovery_primary_label_empty_or_embedded_nul')
            # Some skins expose a separate description. Its absence is explicit;
            # never substitute decorative text or a previous card's description.
            self.ensure_catalog(skin['traits'], skin['as3'])
            description_slots = [slot for group in self.current_catalogs[skin['traits']]['containers']
                                 for slot in group['slots'] if slot.get('name') == 'descriptionField']
            description, description_field, description_path = None, None, None
            if description_slots:
                if len(description_slots) != 1 or description_slots[0].get('storage') != 'reference_wrapper':
                    raise ValueError('discovery_description_binding_ambiguous_or_wrong_storage')
                description_field = self.reference(skin, 'descriptionField', text=True)
                description_path = self.ascend(description_field['display'], display, required=skin['display'])
                if not defer_text:
                    description = self.menu.text(self.nodes[description_field['display']])
                    if '\0' in description:
                        raise ValueError('discovery_description_embedded_nul')
            control = {
                'display': hex(display), 'owner_slot': hex(display_slot), 'as3': hex(row['as3']),
                'as3_owner_slot': hex(row['owner_slot']), 'traits': hex(row['traits']),
                'class': self.classes[row['traits']], 'index_zero_based': position,
                'display_child_index': display_index,
                'fields': {name: self.field_result(row, name, 'boolean', value) for name, value in values.items()},
                'label': text, 'label_display': hex(label['display']), 'description': description,
                'description_display': hex(description_field['display']) if description_field else None,
                'visible_within_root': True,
                'visible_in_game': None, 'activation_available': None,
                'label_to_renderer': [hex(node['address']) for node in path]}
            renderer_out['controls'].append(control)
            renderer_out['texts'].append({'text': text, 'display': hex(label['display']), 'focused': values['_isFocused']})
            skin_out['controls'].append({'as3': hex(row['as3']), 'display': hex(display),
                'skin': hex(skin['as3']), 'skin_traits': hex(skin['traits']), 'skin_class': self.classes[skin['traits']],
                'texts': [{'field': 'labelField', 'as3': hex(label['as3']), 'display': hex(label['display']),
                           'bridge_vtable_rva': hex(TEXT_BRIDGE_VTABLE), 'text': text,
                           'own_visible': self.nodes[label['display']]['own_visible']}], **values})
            if defer_text:
                label_path = self.ascend(label['display'], root['display'], required=display)
                control['label_to_root'] = [hex(node['address']) for node in label_path]
                self.defer_named_text(control, 'label', row, skin, label, 'labelField', control['label_to_root'])
                if description_field is None:
                    control.update(description_instance=None, description_state='absent')
                else:
                    to_root = self.ascend(description_field['display'], root['display'], required=display)
                    control['description_to_renderer'] = [hex(node['address']) for node in description_path]
                    control['description_to_root'] = [hex(node['address']) for node in to_root]
                    self.defer_named_text(control, 'description', row, skin, description_field, 'descriptionField',
                                          control['description_to_root'])
        if focused != [index]:
            raise ValueError('discovery_hmenu_index_and_unique_focus_disagree')
        renderer_out['catalogs'] = {hex(t): self.current_catalogs[t] for t in (panel['traits'], menu['traits'])}
        renderer_out['control_catalogs'] = {hex(t): self.current_catalogs[t] for t in row_traits}
        skin_out['catalogs'] = {hex(t): self.current_catalogs[t] for t in skin_traits}
        renderer_out['focused_leaf_candidate'] = renderer_out['controls'][index]['as3']
        result = {'chain': chain, 'status': ('supported_help' if panel_class == 'components.panels::HMenuPanel'
                                         else 'supported_options'), 'view_class': panel_class,
                'current_renderer_count': count, 'focused_index_zero_based': index}
        if defer_text:
            result['text_collection_contract'] = renderer_out['text_collection_contract'] = TEXT_COLLECTION_CONTRACT

            def validate_texts():
                for control in renderer_out['controls']:
                    self.require_deferred_text(control, 'label', 'discovery_primary_label_empty_or_embedded_nul')
                    if control['description_state'] != 'absent':
                        self.require_deferred_text(control, 'description', 'discovery_description_embedded_nul',
                                                   allow_empty=True)
                for control, text, skin_control in zip(renderer_out['controls'], renderer_out['texts'],
                                                       skin_out['controls']):
                    text['text'] = skin_control['texts'][0]['text'] = control['label']

            self.io.pending_text_validators.append(validate_texts)
        return result
