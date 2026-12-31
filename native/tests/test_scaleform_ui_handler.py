"""Unit tests for the unified Scaleform UI handler."""
from __future__ import annotations

import unittest

from elite_access.i18n import use_language
from native.hubs.scaleform.models import UIFocusSnapshot, UISessionCache
from native.hubs.scaleform.focus_format import _order_and_clean_texts, format_ui_focus
from native.hubs.scaleform.focus_walk import _walk_focus_tree


class _FakeMenu:
    def __init__(self, children_map, texts_map):
        self._children = children_map
        self._texts = texts_map

    def children(self, node):
        return self._children.get(node['address'], ())

    def text(self, node):
        return self._texts[node['address']]


class _FakeGraph:
    def __init__(self, nodes, as3_map, children_map, texts_map, refs_map=None):
        self.nodes = nodes
        self._as3 = as3_map
        self._refs = refs_map or {}
        self.menu = _FakeMenu(children_map, texts_map)

    def from_display(self, addr, slot):
        if addr not in self._as3:
            raise ValueError('no_as3')
        return self._as3[addr]

    def class_name(self, obj):
        return obj['class']

    def value(self, obj, name, kind):
        if name not in obj.get('values', {}):
            raise ValueError('missing')
        return obj['values'][name]

    def binding(self, traits, as3, name, kind):
        return 0

    def reference(self, obj, name):
        ref = self._refs.get((obj['as3'], name))
        if ref is None:
            raise ValueError('missing_ref')
        return ref


class UnifiedScaleformHandlerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._lang_cm = use_language('ko')
        self._lang_cm.__enter__()
        self.addCleanup(self._lang_cm.__exit__, None, None, None)

    def test_order_and_clean_texts_puts_name_before_distance_and_splits_description(self):
        primary, desc = _order_and_clean_texts([
            ('distanceLabel', '10.0km'),
            ('label', 'Coelho Station'),
            ('bracketL', '<'),
            ('bracketR', '>'),
            ('description', 'A starport offering safe harbour and services to pilots.'),
            ('label', 'Coelho Station'),
            ('bad', '$Placeholder;'),
        ])
        self.assertEqual(primary, ('Coelho Station', '10.0km'))
        self.assertEqual(desc, 'A starport offering safe harbour and services to pilots.')

    def test_order_and_clean_texts_places_menu_name_before_long_sentence_even_with_label_field(self):
        primary, desc = _order_and_clean_texts([
            ('textLabel', 'In Solo Play you will not directly encounter other Commanders, but will still share the same galaxy.'),
            ('labelField', 'Solo Play'),
        ])
        self.assertEqual(primary, ('Solo Play',))
        self.assertEqual(
            desc,
            'In Solo Play you will not directly encounter other Commanders, but will still share the same galaxy.',
        )
        snap = UIFocusSnapshot(
            screen_kind='main_menu', root_class='MainMenuApp', screen_label='메인 메뉴',
            section_name=None, section_label=None, popup_label=None,
            control_name=None, control_class='components::HMenuGlowButton',
            texts=primary, description=desc, focused_index=2, enabled=True,
        )
        self.assertEqual(
            format_ui_focus(snap),
            '메인 메뉴, Solo Play, 3번째, 설명: In Solo Play you will not directly encounter other Commanders, but will still share the same galaxy.',
        )

    def test_walk_handles_legacy_verticle_scrolling_list_contacts_tab(self):
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': 'targetListPanel', 'kind': 'container', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x2, 'name': None, 'kind': 'container', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 0x3, 'name': 'row0', 'kind': 'container', 'own_visible': True},
            0x31: {'address': 0x31, 'owner_slot': 0x4, 'name': 'labelTF', 'kind': 'text', 'own_visible': True},
            0x40: {'address': 0x40, 'owner_slot': 0x5, 'name': 'row1', 'kind': 'container', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'components.panels::TargetListPanel', 'values': {}},
            0x20: {'as3': 0x200, 'traits': 2, 'owner_slot': 0x2, 'display': 0x20, 'class': 'deprecated.elite.components::VerticleScrollingList', 'values': {'_isFocused': False}},
            0x30: {'as3': 0x300, 'traits': 3, 'owner_slot': 0x3, 'display': 0x30, 'class': 'components.itemRenderers::TargetListRow', 'values': {'_focused': True}},
            0x40: {'as3': 0x400, 'traits': 3, 'owner_slot': 0x5, 'display': 0x40, 'class': 'components.itemRenderers::TargetListRow', 'values': {'_focused': False}},
        }
        children = {0x10: [nodes[0x20]], 0x20: [nodes[0x30], nodes[0x40]], 0x30: [nodes[0x31]]}
        refs = {(0x200, '_focusedChild'): as3[0x30]}
        g = _FakeGraph(nodes, as3, children, {0x31: 'Coelho Station'}, refs)

        hit = _walk_focus_tree(g, nodes[0x10])
        self.assertIsNotNone(hit)
        self.assertEqual(hit['section_label'], 'Contacts')
        self.assertEqual(hit['texts'], ('Coelho Station',))

    def test_walk_extracts_ancestor_label_for_icon_only_button_in_info_popup(self):
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': 'locationPopup', 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 0x2, 'name': 'actionLabel', 'kind': 'text', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x3, 'name': None, 'kind': 'container', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'components::InfoPopup', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x20: {'as3': 0x200, 'traits': 2, 'owner_slot': 0x3, 'display': 0x20, 'class': 'components.itemRenderers::IconOnlyButton', 'values': {'_isFocused': True, '_enabled': True}},
        }
        g = _FakeGraph(nodes, as3, {0x10: [nodes[0x11], nodes[0x20]]}, {0x11: 'Lock destination'})

        hit = _walk_focus_tree(g, nodes[0x10])
        self.assertIsNotNone(hit)
        self.assertEqual(hit['popup_label'], 'Location Details')
        self.assertEqual(hit['texts'], ('Lock destination',))

    def test_walk_merges_parent_module_name_for_power_list_priority(self):
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': 'moduleManagementPanel', 'kind': 'container', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x2, 'name': None, 'kind': 'container', 'own_visible': True},
            0x21: {'address': 0x21, 'owner_slot': 0x3, 'name': 'label', 'kind': 'text', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 0x4, 'name': 'priority', 'kind': 'container', 'own_visible': True},
            0x31: {'address': 0x31, 'owner_slot': 0x5, 'name': 'value', 'kind': 'text', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'components.panels::ModuleManagementPanel', 'values': {}},
            0x20: {'as3': 0x200, 'traits': 2, 'owner_slot': 0x2, 'display': 0x20, 'class': 'components.modules::PowerListRow', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x30: {'as3': 0x300, 'traits': 3, 'owner_slot': 0x4, 'display': 0x30, 'class': 'components.modules::PowerListPriority', 'values': {'_isFocused': True, '_enabled': True}},
        }
        children = {0x10: [nodes[0x20]], 0x20: [nodes[0x21], nodes[0x30]], 0x30: [nodes[0x31]]}
        g = _FakeGraph(nodes, as3, children, {0x21: 'Pulse Laser', 0x31: '3'})

        hit = _walk_focus_tree(g, nodes[0x10])
        self.assertIsNotNone(hit)
        self.assertEqual(hit['section_label'], 'Modules')
        self.assertEqual(hit['texts'], ('Pulse Laser', '우선순위 3'))

    def test_format_ui_focus_elides_repeated_context_and_supports_full_repeat(self):
        a = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp',
            screen_label='외부 패널', section_name='locationPanel', section_label='내비게이션',
            popup_label=None, control_name='row0', control_class='LocationRow',
            texts=('Matet', '333Ls'), focused_index=0, enabled=True, gui_focus=2,
        )
        b = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp',
            screen_label='외부 패널', section_name='locationPanel', section_label='내비게이션',
            popup_label=None, control_name='row2', control_class='LocationRow',
            texts=('Coelho Station', '10.0km'), focused_index=2, enabled=True, gui_focus=2,
        )
        self.assertEqual(format_ui_focus(a), '외부 패널, 내비게이션, Matet, 333Ls, 1번째')
        self.assertEqual(format_ui_focus(b, prev_obs=a), 'Coelho Station, 10.0km, 3번째')
        self.assertEqual(format_ui_focus(b, prev_obs=a, full=True), '외부 패널, 내비게이션, Coelho Station, 10.0km, 3번째')

    def test_walk_descends_through_outer_layout_wrappers_into_focus_scope(self):
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': None, 'kind': 'container', 'own_visible': True},
            0x15: {'address': 0x15, 'owner_slot': 0x2, 'name': 'contentHeading', 'kind': 'container', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x3, 'name': 'viewContainer', 'kind': 'container', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 0x4, 'name': None, 'kind': 'container', 'own_visible': True},
            0x40: {'address': 0x40, 'owner_slot': 0x5, 'name': 'continueBtn', 'kind': 'container', 'own_visible': True},
            0x41: {'address': 0x41, 'owner_slot': 0x6, 'name': 'labelField', 'kind': 'text', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'components::Content', 'values': {'_isFocused': False, '_isChildFocused': False}},
            0x15: {'as3': 0x150, 'traits': 2, 'owner_slot': 0x2, 'display': 0x15, 'class': 'frontend.components::Heading', 'values': {'_isFocused': False, '_isChildFocused': False}},
            0x20: {'as3': 0x200, 'traits': 3, 'owner_slot': 0x3, 'display': 0x20, 'class': 'core.components::VBox', 'values': {'_isFocused': False, '_isChildFocused': False}},
            0x30: {'as3': 0x300, 'traits': 4, 'owner_slot': 0x4, 'display': 0x30, 'class': 'components.panels::Home', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x40: {'as3': 0x400, 'traits': 5, 'owner_slot': 0x5, 'display': 0x40, 'class': 'components::GlowingHomeButtonLarge', 'values': {'_isFocused': True, '_enabled': True}},
        }
        children = {
            0x10: [nodes[0x15], nodes[0x20]],
            0x20: [nodes[0x30]],
            0x30: [nodes[0x40]],
            0x40: [nodes[0x41]],
        }
        refs = {(0x300, '_mostRecentlyFocusedChild'): as3[0x40]}
        g = _FakeGraph(nodes, as3, children, {0x41: 'CONTINUE'}, refs)

        hit = _walk_focus_tree(g, nodes[0x10])
        self.assertIsNotNone(hit)
        self.assertEqual(hit['texts'], ('CONTINUE',))
        self.assertEqual(hit['control_class'], 'components::GlowingHomeButtonLarge')

    def test_walk_resolves_icon_only_subtab_button_and_viewstack_empty_notice(self):
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': 'cargoPanel', 'kind': 'container', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x2, 'name': 'topLevel', 'kind': 'container', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 0x3, 'name': 'subpanelSelection', 'kind': 'container', 'own_visible': True},
            0x40: {'address': 0x40, 'owner_slot': 0x4, 'name': None, 'kind': 'container', 'own_visible': True},
            0x41: {'address': 0x41, 'owner_slot': 0x5, 'name': None, 'kind': 'container', 'own_visible': True},
            0x50: {'address': 0x50, 'owner_slot': 0x6, 'name': 'viewStack', 'kind': 'container', 'own_visible': True},
            0x51: {'address': 0x51, 'owner_slot': 0x7, 'name': 'notInstalled', 'kind': 'text', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'components.panels::CargoPanel', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x20: {'as3': 0x200, 'traits': 2, 'owner_slot': 0x2, 'display': 0x20, 'class': 'core.components::HBox', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x30: {'as3': 0x300, 'traits': 3, 'owner_slot': 0x3, 'display': 0x30, 'class': 'core.components::VBox', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x40: {'as3': 0x400, 'traits': 4, 'owner_slot': 0x4, 'display': 0x40, 'class': 'core.components::Button', 'values': {'_isFocused': True, '_enabled': True}},
            0x41: {'as3': 0x410, 'traits': 5, 'owner_slot': 0x5, 'display': 0x41, 'class': 'RefineryIcon', 'values': {}},
            0x50: {'as3': 0x500, 'traits': 6, 'owner_slot': 0x6, 'display': 0x50, 'class': 'core.components::ViewStack', 'values': {'_isFocused': False, '_isChildFocused': False}},
        }
        children = {
            0x10: [nodes[0x20]],
            0x20: [nodes[0x30], nodes[0x50]],
            0x30: [nodes[0x40]],
            0x40: [nodes[0x41]],
            0x50: [nodes[0x51]],
        }
        g = _FakeGraph(nodes, as3, children, {0x51: 'No refinery module installed'})

        hit = _walk_focus_tree(g, nodes[0x10])
        self.assertIsNotNone(hit)
        self.assertEqual(hit['section_label'], 'Inventory')
        self.assertEqual(hit['texts'], ('Refinery', 'No refinery module installed'))

    def test_walk_detects_fire_group_selector_focus_indicator(self):
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': 'fireGroupManagementPanel', 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 0x2, 'name': None, 'kind': 'container', 'own_visible': True},
            0x12: {'address': 0x12, 'owner_slot': 0x3, 'name': 'label', 'kind': 'text', 'own_visible': True},
            0x13: {'address': 0x13, 'owner_slot': 0x4, 'name': None, 'kind': 'container', 'own_visible': True},
            0x14: {'address': 0x14, 'owner_slot': 0x5, 'name': 'label', 'kind': 'text', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x6, 'name': None, 'kind': 'container', 'own_visible': True},
            0x21: {'address': 0x21, 'owner_slot': 0x7, 'name': 'label', 'kind': 'text', 'own_visible': True},
            0x22: {'address': 0x22, 'owner_slot': 0x8, 'name': None, 'kind': 'container', 'own_visible': True},
            0x23: {'address': 0x23, 'owner_slot': 0x9, 'name': None, 'kind': 'container', 'own_visible': True},
            0x24: {'address': 0x24, 'owner_slot': 0xa, 'name': 'focusIndicator', 'kind': 'container', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'components.panels::FireGroupManagementPanel', 'values': {}},
            0x11: {'as3': 0x110, 'traits': 2, 'owner_slot': 0x2, 'display': 0x11, 'class': 'components.fireGroups::FireGroupColumn', 'values': {}},
            0x13: {'as3': 0x130, 'traits': 2, 'owner_slot': 0x4, 'display': 0x13, 'class': 'components.fireGroups::FireGroupColumn', 'values': {}},
            0x20: {'as3': 0x200, 'traits': 3, 'owner_slot': 0x6, 'display': 0x20, 'class': 'components.fireGroups::FireGroupRow', 'values': {'_isFocused': False}},
            0x22: {'as3': 0x220, 'traits': 4, 'owner_slot': 0x8, 'display': 0x22, 'class': 'components.fireGroups::FireGroupSelector', 'values': {}},
            0x23: {'as3': 0x230, 'traits': 4, 'owner_slot': 0x9, 'display': 0x23, 'class': 'components.fireGroups::FireGroupSelector', 'values': {}},
        }
        children = {
            0x10: [nodes[0x11], nodes[0x13], nodes[0x20]],
            0x11: [nodes[0x12]],
            0x13: [nodes[0x14]],
            0x20: [nodes[0x21], nodes[0x22], nodes[0x23]],
            0x22: [],
            0x23: [nodes[0x24]],
        }
        g = _FakeGraph(nodes, as3, children, {0x12: 'A', 0x14: '+', 0x21: 'Data Link Scanner'})

        hit = _walk_focus_tree(g, nodes[0x10])
        self.assertIsNotNone(hit)
        self.assertEqual(hit['section_label'], 'Fire Groups')
        self.assertEqual(hit['texts'], ('Data Link Scanner', '새 그룹', '비어 있음'))

    def test_walk_reads_mission_category_header_and_empty_notice(self):
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': 'missionPanel', 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 0x2, 'name': 'header', 'kind': 'text', 'own_visible': True},
            0x12: {'address': 0x12, 'owner_slot': 0x3, 'name': 'noMissions', 'kind': 'text', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x4, 'name': None, 'kind': 'container', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 0x5, 'name': None, 'kind': 'container', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'components.panels::MissionManagementNew', 'values': {}},
            0x20: {'as3': 0x200, 'traits': 2, 'owner_slot': 0x4, 'display': 0x20, 'class': 'deprecated.elite.components::VerticleScrollingList', 'values': {'_isFocused': False}},
            0x30: {'as3': 0x300, 'traits': 3, 'owner_slot': 0x5, 'display': 0x30, 'class': 'MissionCategoryItem', 'values': {'_isFocused': True}},
        }
        children = {0x10: [nodes[0x20], nodes[0x11], nodes[0x12]], 0x20: [nodes[0x30]], 0x30: []}
        refs = {(0x200, '_focusedChild'): as3[0x30]}
        g = _FakeGraph(nodes, as3, children, {0x11: 'Claims', 0x12: 'No outstanding claims'}, refs)

        hit = _walk_focus_tree(g, nodes[0x10])
        self.assertIsNotNone(hit)
        self.assertEqual(hit['section_label'], 'Transactions')
        self.assertEqual(hit['texts'], ('Claims', 'No outstanding claims'))

    def test_walk_summary_panel_container_focus_and_audio_fallback_labels(self):
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': 'summaryPanel', 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 0x2, 'name': 'locationLabel', 'kind': 'text', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x3, 'name': None, 'kind': 'container', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'components.panels::SummaryPanel', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x20: {'as3': 0x200, 'traits': 2, 'owner_slot': 0x3, 'display': 0x20, 'class': 'core.components::VBox', 'values': {'_isFocused': True, '_isChildFocused': False}},
        }
        g = _FakeGraph(nodes, as3, {0x10: [nodes[0x11], nodes[0x20]], 0x20: []}, {0x11: 'Matet system'})

        hit = _walk_focus_tree(g, nodes[0x10])
        self.assertIsNotNone(hit)
        self.assertEqual(hit['section_label'], 'Summary')
        self.assertEqual(hit['texts'], ('Matet system',))

        audio_snap = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitInternalPanelApp', screen_label='Internal Panel',
            section_name='audioPanel', section_label='Audio', popup_label=None,
            control_name='playBtn', control_class='core.components::Button', texts=(), gui_focus=1,
        )
        self.assertEqual(format_ui_focus(audio_snap), 'Internal Panel, Audio, Play or pause')

    def test_walk_prefers_sibling_icon_button_label_over_generic_button_icon(self):
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': None, 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 0x2, 'name': 'iconButtonLabel', 'kind': 'text', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x3, 'name': None, 'kind': 'container', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 0x4, 'name': None, 'kind': 'container', 'own_visible': True},
            0x31: {'address': 0x31, 'owner_slot': 0x5, 'name': 'icon', 'kind': 'container', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'Elite4CockpitServicesPanelApp', 'values': {}},
            0x20: {'as3': 0x200, 'traits': 2, 'owner_slot': 0x3, 'display': 0x20, 'class': 'components::IconButtonList', 'values': {'_isFocused': False}},
            0x30: {'as3': 0x300, 'traits': 3, 'owner_slot': 0x4, 'display': 0x30, 'class': 'components::IconButton', 'values': {'_isFocused': True, '_enabled': True}},
            0x31: {'as3': 0x310, 'traits': 4, 'owner_slot': 0x5, 'display': 0x31, 'class': 'ButtonIcon', 'values': {}},
        }
        children = {
            0x10: [nodes[0x11], nodes[0x20]],
            0x20: [nodes[0x30]],
            0x30: [nodes[0x31]],
        }
        g = _FakeGraph(nodes, as3, children, {0x11: 'Go to hangar'})

        hit = _walk_focus_tree(g, nodes[0x10])
        self.assertIsNotNone(hit)
        self.assertEqual(hit['texts'], ('Go to hangar',))

    def test_format_hud_telemetry_covers_speed_distance_vitals_and_edge_cases(self):
        from native.hubs.scaleform.models import HudTelemetrySnapshot
        from native.hubs.scaleform.hud.telemetry_format import format_hud_telemetry

        flying = HudTelemetrySnapshot(
            speed_text='136',
            throttle_desired=0.624,
            heat_text='36%',
            shield_text='100%',
            hull_text='98%',
            target_name='Coelho Station',
            target_distance='3.42km',
            validated=True,
        )
        self.assertEqual(format_hud_telemetry(flying, 'speed'), '속도 136 m/s, 스로틀 62%')
        self.assertEqual(format_hud_telemetry(flying, 'distance'), 'Coelho Station, 거리 3.42km')
        self.assertEqual(format_hud_telemetry(flying, 'vitals'), '보호막 100%, 선체 98%, 열 36%')
        self.assertEqual(format_hud_telemetry(flying, 'summary'), '속도 136 m/s, Coelho Station 3.42km')

        reverse = HudTelemetrySnapshot(
            speed_text='130', throttle_desired=-0.995, target_name='Coelho Station', target_distance='8.96km', validated=True,
        )
        self.assertEqual(format_hud_telemetry(reverse, 'speed'), '후진 130 m/s, 후진 스로틀 100%')
        self.assertEqual(format_hud_telemetry(reverse, 'summary'), '후진 130 m/s, Coelho Station 8.96km')

        reverse_signed = HudTelemetrySnapshot(speed_text='-45', throttle_desired=-0.5, validated=True)
        self.assertEqual(format_hud_telemetry(reverse_signed, 'speed'), '후진 45 m/s, 후진 스로틀 50%')

        docked = HudTelemetrySnapshot(speed_text='0', throttle_desired=0.0, validated=True)
        self.assertEqual(format_hud_telemetry(docked, 'speed', docked=True), '속도 0 m/s, 도킹 중')
        self.assertEqual(format_hud_telemetry(docked, 'distance'), '선택된 목적지나 표적 없음')
        self.assertEqual(
            format_hud_telemetry(docked, 'distance', destination_fallback='Coelho Station'),
            'Coelho Station, 거리 미표시',
        )

        sc = HudTelemetrySnapshot(
            speed_text='30.0 km/s',
            throttle_desired=0.75,
            target_name='Matet 3',
            target_distance='14.2Ls',
            cruise_alignment='SAFE DISENGAGE READY',
            validated=True,
        )
        self.assertEqual(format_hud_telemetry(sc, 'speed', supercruise=True), '속도 30.0 km/s, 가속 게이지 75%')
        sc_zero = HudTelemetrySnapshot(speed_text='30.0 km/s', throttle_desired=0.0, validated=True)
        self.assertEqual(format_hud_telemetry(sc_zero, 'speed', supercruise=True), '속도 30.0 km/s, 스로틀 0%')
        self.assertEqual(format_hud_telemetry(sc, 'distance'), 'Matet 3, 거리 14.2 광초, SAFE DISENGAGE READY')
        mm = HudTelemetrySnapshot(target_name='Coelho Station', target_distance='7.93Mm', validated=True)
        self.assertEqual(format_hud_telemetry(mm, 'distance'), 'Coelho Station, 거리 7.93 메가미터')
        self.assertEqual(format_hud_telemetry(None, 'speed'), '속도 정보 확인 불가')

    def test_compass_vector_and_direction_formatting(self):
        from native.hubs.scaleform.models import CompassSnapshot
        from native.hubs.scaleform.hud.compass_math import (
            compass_vector_from_twips,
            format_compass_direction,
        )

        # Dead center in front -> (0, +1, 0), aligned
        vec, az, el, off, aligned = compass_vector_from_twips(0, 0, 1)
        self.assertEqual(vec, (0.0, 1.0, 0.0))
        self.assertEqual(az, 0.0)
        self.assertEqual(el, 0.0)
        self.assertEqual(off, 0.0)
        self.assertTrue(aligned)

        # Right equator (+640, 0) -> (+1, 0, 0), 90 deg right
        vec_r, az_r, el_r, off_r, al_r = compass_vector_from_twips(640, 0, 1)
        self.assertEqual(vec_r, (1.0, 0.0, 0.0))
        self.assertAlmostEqual(az_r, 90.0, places=1)
        self.assertEqual(el_r, 0.0)
        self.assertAlmostEqual(off_r, 90.0, places=1)
        self.assertFalse(al_r)

        # Flash +Y is down, so negative raw_y means UP (+Z)
        vec_u, az_u, el_u, off_u, al_u = compass_vector_from_twips(0, -320, 1)
        self.assertGreater(vec_u[2], 0.45)
        self.assertGreater(el_u, 25.0)
        self.assertFalse(al_u)

        # Behind center (0, 0, prev_dir=3) -> (0, -1, 0), 180 deg, never aligned
        vec_b, az_b, el_b, off_b, al_b = compass_vector_from_twips(0, 0, 3)
        self.assertEqual(vec_b, (0.0, -1.0, 0.0))
        self.assertAlmostEqual(off_b, 180.0, places=1)
        self.assertFalse(al_b)

        # Cyan FSD / Escape Vector modes: prev_dir=2 (front) and prev_dir=4 (behind)
        vec_f2, az_f2, el_f2, off_f2, al_f2 = compass_vector_from_twips(0, 0, 2)
        self.assertEqual(vec_f2, (0.0, 1.0, 0.0))
        self.assertEqual(off_f2, 0.0)
        self.assertTrue(al_f2)

        vec_b4, az_b4, el_b4, off_b4, al_b4 = compass_vector_from_twips(306, 509, 4)
        self.assertLess(vec_b4[1], 0.0)
        self.assertGreater(off_b4, 90.0)
        self.assertFalse(al_b4)

        # Formatting checks
        snap_aligned = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, vector=(0.0, 1.0, 0.0),
            azimuth_deg=0.0, elevation_deg=0.0, off_axis_deg=1.0, aligned=True, validated=True,
        )
        self.assertEqual(format_compass_direction(snap_aligned, destination_name='Coelho Station'), 'Coelho Station, 정면 정렬')
        snap_ru = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, vector=(0.5, 0.7, 0.5),
            azimuth_deg=35.0, elevation_deg=30.0, off_axis_deg=45.0, aligned=False, validated=True,
        )
        self.assertEqual(format_compass_direction(snap_ru), '앞쪽, 오른쪽 35도, 위 30도')
        self.assertEqual(format_compass_direction(snap_ru, concise=True), '오른쪽 35도, 위 30도')
        snap_overhead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, vector=(0.002, 0.04, 0.999),
            azimuth_deg=0.1, elevation_deg=87.7, off_axis_deg=87.7, aligned=False, validated=True,
        )
        self.assertEqual(
            format_compass_direction(snap_overhead, destination_name='Coelho Station'),
            'Coelho Station, 앞쪽, 좌우 정면, 위 88도',
        )
        self.assertEqual(format_compass_direction(CompassSnapshot(active=False)), '선택된 목적지 없음')

    def test_starport_services_root_priority_and_filters(self):
        from native.hubs.scaleform.labels import GUI_FOCUS_TO_ROOT, ROOT_PRIORITY

        self.assertEqual(GUI_FOCUS_TO_ROOT[5][0], 'StationMenu2App')
        # Pause/dialog beats Starport sub-apps, sub-apps beat hub, hub beats dock menu.
        self.assertLess(ROOT_PRIORITY['DialogBoxApp'][0], ROOT_PRIORITY['MainMenuApp'][0])
        self.assertLess(ROOT_PRIORITY['MainMenuApp'][0], ROOT_PRIORITY['MissionBoardApp'][0])
        self.assertLess(ROOT_PRIORITY['MissionBoardApp'][0], ROOT_PRIORITY['StationMenu2App'][0])
        self.assertLess(ROOT_PRIORITY['TradeCargoMenu2App'][0], ROOT_PRIORITY['StationMenu2App'][0])
        self.assertLess(ROOT_PRIORITY['ShipShop2App'][0], ROOT_PRIORITY['StationMenu2App'][0])
        self.assertLess(ROOT_PRIORITY['Outfitting3App'][0], ROOT_PRIORITY['StationMenu2App'][0])
        self.assertLess(ROOT_PRIORITY['StationContactApp'][0], ROOT_PRIORITY['StationMenu2App'][0])
        self.assertLess(ROOT_PRIORITY['StationMenu2App'][0], ROOT_PRIORITY['Elite4CockpitServicesPanelApp'][0])

        # Commodities market tile must ignore decorative percentages under backgroundIconAsset.
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': None, 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 0x2, 'name': 'labelField', 'kind': 'text', 'own_visible': True},
            0x12: {'address': 0x12, 'owner_slot': 0x3, 'name': 'infoField', 'kind': 'text', 'own_visible': True},
            0x13: {'address': 0x13, 'owner_slot': 0x4, 'name': 'backgroundIconAsset', 'kind': 'container', 'own_visible': True},
            0x14: {'address': 0x14, 'owner_slot': 0x5, 'name': '', 'kind': 'text', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10,
                   'class': 'stationservices.components.ItemRenderers::NavigationStationButton',
                   'values': {'_isFocused': True, '_enabled': True}},
        }
        children = {0x10: [nodes[0x11], nodes[0x12], nodes[0x13]], 0x13: [nodes[0x14]]}
        g = _FakeGraph(nodes, as3, children, {0x11: 'Commodities market', 0x12: 'Agriculture', 0x14: '82.7%'})
        hit = _walk_focus_tree(g, nodes[0x10], root_class='StationMenu2App')
        self.assertIsNotNone(hit)
        self.assertEqual(hit['texts'], ('Commodities market', 'Agriculture'))

    def test_starport_ship_services_icon_button_and_contacts_popup_and_outfitting_slots(self):
        # 1. Ship Services DSStationButton inside StationMenu2App StatusPanel/shipStatusContainer
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': 'statusPanel', 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 0x2, 'name': 'commanderNameLabel', 'kind': 'text', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x3, 'name': 'shipStatusContainer', 'kind': 'container', 'own_visible': True},
            0x21: {'address': 0x21, 'owner_slot': 0x4, 'name': 'shipNameLabel', 'kind': 'text', 'own_visible': True},
            0x22: {'address': 0x22, 'owner_slot': 0x5, 'name': '', 'kind': 'text', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 0x6, 'name': None, 'kind': 'container', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'components::StatusPanel', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x20: {'as3': 0x200, 'traits': 2, 'owner_slot': 0x3, 'display': 0x20, 'class': 'core.components::VBox', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x30: {'as3': 0x300, 'traits': 3, 'owner_slot': 0x6, 'display': 0x30, 'class': 'stationservices.components.ItemRenderers::DSStationButton', 'values': {'_isFocused': True, '_enabled': True}},
        }
        children = {0x10: [nodes[0x11], nodes[0x20]], 0x20: [nodes[0x21], nodes[0x22], nodes[0x30]], 0x30: []}
        g = _FakeGraph(nodes, as3, children, {0x11: 'CMDR TESTER ONE', 0x21: 'Sidewinder', 0x22: 'Outfitting\r'})
        hit = _walk_focus_tree(g, nodes[0x10], root_class='StationMenu2App')
        self.assertIsNotNone(hit)
        self.assertIsNone(hit['section_label'])
        self.assertEqual(hit['texts'], ('Outfitting',))

        # 2. Contacts popup (StationContactPopup has _isFocused=False, _isChildFocused=False, and GridListSkin holds ContactButton)
        c_nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': 'contactsPopup', 'kind': 'container', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x2, 'name': 'content', 'kind': 'container', 'own_visible': True},
            0x25: {'address': 0x25, 'owner_slot': 0x2, 'name': None, 'kind': 'container', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 0x3, 'name': None, 'kind': 'container', 'own_visible': True},
            0x31: {'address': 0x31, 'owner_slot': 0x4, 'name': 'labelField', 'kind': 'text', 'own_visible': True},
            0x32: {'address': 0x32, 'owner_slot': 0x5, 'name': 'sublabelField', 'kind': 'text', 'own_visible': True},
        }
        c_as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'stationservices.components::StationContactPopup', 'values': {'_isFocused': False, '_isChildFocused': False}},
            0x20: {'as3': 0x200, 'traits': 2, 'owner_slot': 0x2, 'display': 0x20, 'class': 'stationservices.components::BasicPanel', 'values': {'_isFocused': False}},
            0x25: {'as3': 0x250, 'traits': 5, 'owner_slot': 0x2, 'display': 0x25, 'class': 'elite.skins::GridListSkin', 'values': {}},
            0x30: {'as3': 0x300, 'traits': 3, 'owner_slot': 0x3, 'display': 0x30, 'class': 'stationservices.components.ItemRenderers::ContactButton', 'values': {'_isFocused': True, '_enabled': True}},
        }
        c_g = _FakeGraph(c_nodes, c_as3, {0x10: [c_nodes[0x20]], 0x20: [c_nodes[0x25]], 0x25: [c_nodes[0x30]], 0x30: [c_nodes[0x31], c_nodes[0x32]]},
                         {0x31: 'Administrative Contact', 0x32: 'Milan Hicks'})
        c_hit = _walk_focus_tree(c_g, c_nodes[0x10], root_class='StationMenu2App')
        self.assertIsNotNone(c_hit)
        self.assertEqual(c_hit['popup_label'], 'Contacts')
        self.assertEqual(c_hit['texts'], ('Administrative Contact', 'Milan Hicks'))

        # 3. Outfitting3App ItemSlotGroupButton resolved from _icon / _groupName slot metadata
        o_nodes = {0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': None, 'kind': 'container', 'own_visible': True}}
        o_as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10,
                   'class': 'itemRenderers::ItemSlotGroupButton',
                   'values': {'_isFocused': True, '_enabled': True, '_icon': 'assets.HardpointsIcon', '_groupName': '$Outfitting2_Hardpoints;'}},
        }
        o_g = _FakeGraph(o_nodes, o_as3, {0x10: []}, {})
        o_hit = _walk_focus_tree(o_g, o_nodes[0x10], root_class='Outfitting3App')
        self.assertIsNotNone(o_hit)
        self.assertEqual(o_hit['texts'], ('Hardpoints',))

    def test_walk_reads_navigation_hud_popup_filters_and_death_insurance_root(self):
        from native.hubs.scaleform.labels import ROOT_PRIORITY

        self.assertIn('DeathInsuranceMenu2App', ROOT_PRIORITY)
        self.assertEqual(ROOT_PRIORITY['DeathInsuranceMenu2App'][2], 'Rebuy')

        # deprecated.elite.components::HUDPopup -> inputHandler._focusedItem -> HUDPopupRadioButton (checked/unchecked)
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': 'popup', 'kind': 'container', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x2, 'name': None, 'kind': 'container', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 0x3, 'name': None, 'kind': 'container', 'own_visible': True},
            0x31: {'address': 0x31, 'owner_slot': 0x4, 'name': 'label', 'kind': 'text', 'own_visible': True},
            0x32: {'address': 0x32, 'owner_slot': 0x5, 'name': 'check', 'kind': 'container', 'own_visible': True},
            0x40: {'address': 0x40, 'owner_slot': 0x6, 'name': None, 'kind': 'container', 'own_visible': True},
            0x41: {'address': 0x41, 'owner_slot': 0x7, 'name': 'label', 'kind': 'text', 'own_visible': True},
            0x42: {'address': 0x42, 'owner_slot': 0x8, 'name': 'check', 'kind': 'container', 'own_visible': False},
        }
        ih_obj = {'as3': 0x900, 'traits': 9, 'owner_slot': 0x9, 'class': 'deprecated.core.focus::ListLinearFocusInputHandler', 'values': {}}
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'deprecated.elite.components::HUDPopup', 'values': {}},
            0x20: {'as3': 0x200, 'traits': 2, 'owner_slot': 0x2, 'display': 0x20, 'class': 'deprecated.core.components::List', 'values': {'_isFocused': False}},
            0x30: {'as3': 0x300, 'traits': 3, 'owner_slot': 0x3, 'display': 0x30, 'class': 'deprecated.elite.components::HUDPopupRadioButton', 'values': {}},
            0x40: {'as3': 0x400, 'traits': 3, 'owner_slot': 0x6, 'display': 0x40, 'class': 'deprecated.elite.components::HUDPopupRadioButton', 'values': {}},
        }
        children = {
            0x10: [nodes[0x20]],
            0x20: [nodes[0x30], nodes[0x40]],
            0x30: [nodes[0x31], nodes[0x32]],
            0x40: [nodes[0x41], nodes[0x42]],
        }
        # Focus item 0 (Stars, checked=True)
        g1 = _FakeGraph(nodes, as3, children, {0x31: 'Stars', 0x41: 'Asteroid Clusters'}, {
            (0x100, 'inputHandler'): ih_obj,
            (0x900, '_focusedItem'): as3[0x30],
        })
        hit1 = _walk_focus_tree(g1, nodes[0x10], root_class='CockpitExternalPanelApp')
        self.assertIsNotNone(hit1)
        self.assertEqual(hit1['popup_label'], 'Filters')
        self.assertEqual(hit1['texts'], ('Stars', '선택됨'))
        self.assertEqual(hit1['focused_index'], 0)

        # Focus item 1 (Asteroid Clusters, checked=False)
        g2 = _FakeGraph(nodes, as3, children, {0x31: 'Stars', 0x41: 'Asteroid Clusters'}, {
            (0x100, 'inputHandler'): ih_obj,
            (0x900, '_focusedItem'): as3[0x40],
        })
        hit2 = _walk_focus_tree(g2, nodes[0x10], root_class='CockpitExternalPanelApp')
        self.assertIsNotNone(hit2)
        self.assertEqual(hit2['texts'], ('Asteroid Clusters', '선택 안 됨'))
        self.assertEqual(hit2['focused_index'], 1)

    def test_walk_reads_mission_details_panel_briefing_box(self):
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': 'missionDetails', 'kind': 'container', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x2, 'name': 'instance986', 'kind': 'container', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 0x3, 'name': None, 'kind': 'container', 'own_visible': True},
            0x31: {'address': 0x31, 'owner_slot': 0x4, 'name': 'labelField', 'kind': 'text', 'own_visible': True},
            0x32: {'address': 0x32, 'owner_slot': 0x5, 'name': '', 'kind': 'text', 'own_visible': True},
            0x33: {'address': 0x33, 'owner_slot': 0x6, 'name': 'amountLabel', 'kind': 'text', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10,
                   'class': 'components.NewMissionBoard.panels::MissionDetailsPanel',
                   'values': {'_isFocused': False, '_isChildFocused': True}},
            0x20: {'as3': 0x200, 'traits': 2, 'owner_slot': 0x2, 'display': 0x20,
                   'class': 'core.components::Box',
                   'values': {'_isFocused': True, '_enabled': True}},
            0x30: {'as3': 0x300, 'traits': 3, 'owner_slot': 0x3, 'display': 0x30,
                   'class': 'components.NewMissionBoard.components::MissionInformationFolder',
                   'values': {'_isFocused': False}},
        }
        children = {
            0x10: [nodes[0x20], nodes[0x30]],
            0x20: [],
            0x30: [nodes[0x31], nodes[0x32], nodes[0x33]],
        }
        g = _FakeGraph(nodes, as3, children, {
            0x31: 'Courier Job Available',
            0x32: 'Deliver data to Dimery Prospect in the Dromi system.\r',
            0x33: '27,635 Cr',
        })
        hit = _walk_focus_tree(g, nodes[0x10], root_class='MissionBoardApp')
        self.assertIsNotNone(hit)
        self.assertEqual(hit['section_label'], 'Mission Details')
        self.assertIn('Courier Job Available', hit['texts'])
        self.assertIn('27,635 Cr', hit['texts'])
        self.assertIn('Deliver data to Dimery Prospect in the Dromi system.', hit['description'])

    def test_depth_zero_checks_top_z_order_overlay_before_background_panels(self):
        # At depth 0, a visible MissionDetailsPanel overlay at index 1 must be checked before
        # a background panels container at index 0 (and attach mission briefing on 'Close').
        nodes = {
            0x01: {'address': 0x01, 'owner_slot': 0x1, 'name': None, 'kind': 'container', 'own_visible': True},
            0x10: {'address': 0x10, 'owner_slot': 0x2, 'name': 'panels', 'kind': 'container', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x3, 'name': 'instance1045', 'kind': 'container', 'own_visible': True},
            0x21: {'address': 0x21, 'owner_slot': 0x4, 'name': None, 'kind': 'container', 'own_visible': True},
            0x22: {'address': 0x22, 'owner_slot': 0x5, 'name': 'labelField', 'kind': 'text', 'own_visible': True},
            0x23: {'address': 0x23, 'owner_slot': 0x6, 'name': 'title', 'kind': 'text', 'own_visible': True},
        }
        as3 = {
            0x01: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x01, 'class': 'components::Content', 'values': {}},
            0x20: {'as3': 0x200, 'traits': 2, 'owner_slot': 0x3, 'display': 0x20, 'class': 'components.panels::MissionDetailsPanel', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x21: {'as3': 0x210, 'traits': 3, 'owner_slot': 0x4, 'display': 0x21, 'class': 'core.components::Button', 'values': {'_isFocused': True, '_enabled': True}},
        }
        # Make background panels fail if touched to prove overlay is visited first!
        class _GuardGraph(_FakeGraph):
            def from_display(self, addr, slot):
                if addr == 0x10:
                    raise AssertionError('background panels should not be walked before visible top overlay')
                return super().from_display(addr, slot)

        children = {0x01: [nodes[0x10], nodes[0x20]], 0x20: [nodes[0x21], nodes[0x23]], 0x21: [nodes[0x22]]}
        g = _GuardGraph(nodes, as3, children, {0x22: 'Close', 0x23: 'Courier Job Available'})
        hit = _walk_focus_tree(g, nodes[0x01], root_class='CockpitExternalPanelApp')
        self.assertIsNotNone(hit)
        self.assertEqual(hit['section_label'], 'Mission Details')
        self.assertEqual(hit['texts'], ('Close',))
        self.assertIn('Courier Job Available', hit['description'])

    def test_outfitting_grid_menu_skin_shop_item_price_and_button_ordering(self):
        from native.hubs.scaleform.screens.widgets import _is_non_interactive_chrome

        self.assertFalse(_is_non_interactive_chrome('elite.skins::GridMenuSkin'))

        # ShopBrowserScreen -> mainArea -> [left VBox -> VGridMenu -> GridMenuSkin -> ShopItem, right VBox -> infoBox]
        nodes = {
            0x01: {'address': 0x01, 'owner_slot': 0x1, 'name': 'mainArea', 'kind': 'container', 'own_visible': True},
            0x02: {'address': 0x02, 'owner_slot': 0x2, 'name': '', 'kind': 'container', 'own_visible': True},
            0x10: {'address': 0x10, 'owner_slot': 0x3, 'name': '', 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 0x4, 'name': 'itemMenu', 'kind': 'container', 'own_visible': True},
            0x12: {'address': 0x12, 'owner_slot': 0x5, 'name': '', 'kind': 'container', 'own_visible': True},
            0x13: {'address': 0x13, 'owner_slot': 0x6, 'name': '', 'kind': 'container', 'own_visible': True},
            0x14: {'address': 0x14, 'owner_slot': 0x7, 'name': 'textField', 'kind': 'text', 'own_visible': True},
            0x15: {'address': 0x15, 'owner_slot': 0x8, 'name': 'textField', 'kind': 'text', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x9, 'name': '', 'kind': 'container', 'own_visible': True},
            0x21: {'address': 0x21, 'owner_slot': 0xA, 'name': 'infoBox', 'kind': 'container', 'own_visible': True},
            0x22: {'address': 0x22, 'owner_slot': 0xB, 'name': 'itemCost', 'kind': 'container', 'own_visible': True},
            0x23: {'address': 0x23, 'owner_slot': 0xC, 'name': 'costLabel', 'kind': 'container', 'own_visible': True},
            0x24: {'address': 0x24, 'owner_slot': 0xD, 'name': 'textField', 'kind': 'text', 'own_visible': True},
        }
        as3 = {
            0x01: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x01, 'class': 'core.components::HBox', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x10: {'as3': 0x110, 'traits': 2, 'owner_slot': 0x3, 'display': 0x10, 'class': 'core.components::VBox', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x11: {'as3': 0x111, 'traits': 3, 'owner_slot': 0x4, 'display': 0x11, 'class': 'core.components::VGridMenu', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x12: {'as3': 0x112, 'traits': 4, 'owner_slot': 0x5, 'display': 0x12, 'class': 'elite.skins::GridMenuSkin', 'values': {'_focusedIndex': 0}},
            0x13: {'as3': 0x113, 'traits': 5, 'owner_slot': 0x6, 'display': 0x13, 'class': 'itemRenderers::ShopItem', 'values': {'_isFocused': True, '_enabled': True}},
            0x20: {'as3': 0x120, 'traits': 6, 'owner_slot': 0x9, 'display': 0x20, 'class': 'core.components::VBox', 'values': {'_isFocused': False, '_isChildFocused': False}},
            0x21: {'as3': 0x121, 'traits': 7, 'owner_slot': 0xA, 'display': 0x21, 'class': 'components::ShopItemDetailsPanel', 'values': {}, 'refs': {'itemCost': 0x22}},
            0x22: {'as3': 0x122, 'traits': 8, 'owner_slot': 0xB, 'display': 0x22, 'class': 'components::ItemCost', 'own_visible': True, 'values': {}, 'refs': {'costLabel': 0x23}},
            0x23: {'as3': 0x123, 'traits': 9, 'owner_slot': 0xC, 'display': 0x23, 'class': 'core.components::Label', 'own_visible': True, 'values': {}},
        }
        children = {
            0x01: [nodes[0x02]],
            0x02: [nodes[0x10], nodes[0x20]],
            0x10: [nodes[0x11]],
            0x11: [nodes[0x12]],
            0x12: [nodes[0x13]],
            0x13: [nodes[0x14], nodes[0x15]],
            0x20: [nodes[0x21]],
            0x23: [nodes[0x24]],
        }
        class _ShopGraph(_FakeGraph):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.nodes = nodes
            def reference(self, item, name, *, text=False):
                ref_addr = item.get('refs', {}).get(name)
                if ref_addr is None:
                    raise KeyError(name)
                return as3[ref_addr]

        g = _ShopGraph(nodes, as3, children, {0x14: 'Frame Shift Drive', 0x15: '2E', 0x24: '1,978 Cr'})
        hit = _walk_focus_tree(g, nodes[0x01], root_class='Outfitting3App')
        self.assertIsNotNone(hit)
        self.assertEqual(hit['texts'], ('2E', 'Frame Shift Drive', '1,978 Cr'))
        self.assertEqual(hit['focused_index'], 0)

        # ButtonWithDescription puts title before long description / short price
        btn_nodes = {
            0x30: {'address': 0x30, 'owner_slot': 0x1, 'name': None, 'kind': 'container', 'own_visible': True},
            0x31: {'address': 0x31, 'owner_slot': 0x2, 'name': 'labelField', 'kind': 'text', 'own_visible': True},
            0x32: {'address': 0x32, 'owner_slot': 0x3, 'name': 'labelField', 'kind': 'text', 'own_visible': True},
        }
        btn_as3 = {
            0x30: {'as3': 0x300, 'traits': 10, 'owner_slot': 0x1, 'display': 0x30, 'class': 'components::ButtonWithDescription', 'values': {'_isFocused': True}},
        }
        g_btn = _FakeGraph(btn_nodes, btn_as3, {0x30: [btn_nodes[0x31], btn_nodes[0x32]]}, {
            0x31: 'Browse through available and stored modules',
            0x32: 'Replace module',
        })
        h_btn = _walk_focus_tree(g_btn, btn_nodes[0x30], root_class='Outfitting3App')
        self.assertEqual(h_btn['texts'], ('Replace module',))
        self.assertEqual(h_btn['description'], 'Browse through available and stored modules')

        g_buy = _FakeGraph(btn_nodes, btn_as3, {0x30: [btn_nodes[0x31], btn_nodes[0x32]]}, {
            0x31: '1,978 Cr',
            0x32: 'Buy and equip',
        })
        h_buy = _walk_focus_tree(g_buy, btn_nodes[0x30], root_class='Outfitting3App')
        self.assertEqual(h_buy['texts'], ('Buy and equip', '1,978 Cr'))

        # ShopGroupButton puts category name before numeric badges
        grp_as3 = {
            0x30: {'as3': 0x300, 'traits': 11, 'owner_slot': 0x1, 'display': 0x30, 'class': 'itemRenderers::ShopGroupButton', 'values': {'_isFocused': True}},
        }
        grp_nodes = {**btn_nodes, 0x33: {'address': 0x33, 'owner_slot': 0x4, 'name': 'labelField', 'kind': 'text', 'own_visible': True}}
        g_grp = _FakeGraph(grp_nodes, grp_as3, {0x30: [grp_nodes[0x31], grp_nodes[0x32], grp_nodes[0x33]]}, {
            0x31: '24', 0x32: '59', 0x33: 'All modules',
        })
        h_grp = _walk_focus_tree(g_grp, grp_nodes[0x30], root_class='Outfitting3App')
        self.assertEqual(h_grp['texts'], ('All modules', '24', '59'))

    def test_focused_index_jumps_directly_to_deep_row_in_o1(self):
        # 60-row Navigation/Mission list with focused row at index 55 (> 48 cap).
        # _walk_focus_tree must hit row 55 immediately without inspecting rows 0..54!
        nodes = {
            0x01: {'address': 0x01, 'owner_slot': 0x1, 'name': 'list', 'kind': 'container', 'own_visible': True},
        }
        as3 = {
            0x01: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x01, 'class': 'core.components::List',
                   'values': {'_isFocused': False, '_isChildFocused': True, '_focusedIndex': 55}},
        }
        row_nodes = []
        children = {0x01: row_nodes}
        texts = {}
        for i in range(60):
            r_addr = 0x1000 + i * 2
            t_addr = r_addr + 1
            rn = {'address': r_addr, 'owner_slot': r_addr, 'name': f'row{i}', 'kind': 'container', 'own_visible': True}
            tn = {'address': t_addr, 'owner_slot': t_addr, 'name': 'labelField', 'kind': 'text', 'own_visible': True}
            nodes[r_addr] = rn
            nodes[t_addr] = tn
            row_nodes.append(rn)
            children[r_addr] = [tn]
            texts[t_addr] = f'Nav Target {i}'
            as3[r_addr] = {
                'as3': 0x5000 + i, 'traits': 2, 'owner_slot': r_addr, 'display': r_addr,
                'class': 'components.itemRenderers::LocationRow',
                'values': {'_isFocused': (i == 55), '_isChildFocused': False},
            }

        visited_rows = []
        class _CountingGraph(_FakeGraph):
            def from_display(self, addr, slot):
                if addr >= 0x1000:
                    visited_rows.append((addr - 0x1000) // 2)
                return super().from_display(addr, slot)

        g = _CountingGraph(nodes, as3, children, texts)
        # depth=1 so depth-0 Z-order reversal doesn't apply; matches real nested List containers.
        hit = _walk_focus_tree(g, nodes[0x01], root_class='CockpitExternalPanelApp', depth=1)
        self.assertIsNotNone(hit)
        self.assertEqual(hit['texts'], ('Nav Target 55',))
        self.assertEqual(hit['focused_index'], 55)
        self.assertEqual(visited_rows, [55], 'Must inspect row 55 directly in O(1), not rows 0..54')

    def test_ui_read_aborted_is_exception_and_uses_discard_or_end_retry_fallback(self):
        from pathlib import Path
        from unittest.mock import patch
        from native.hubs.scaleform.constants import BUILD_ID
        from native.collector.packet_session import PacketAnchorChanged
        from native.hubs.scaleform.models import UIReadAborted
        from native.hubs.scaleform.focus import read_active_ui_focus

        self.assertTrue(issubclass(UIReadAborted, Exception))

        # 1. UIReadAborted must propagate out of _walk_focus_tree (never swallowed by except Exception).
        nodes = {0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': None, 'kind': 'container', 'own_visible': True}}
        class _AbortingGraph(_FakeGraph):
            def from_display(self, addr, slot):
                raise UIReadAborted()
        with self.assertRaises(UIReadAborted):
            _walk_focus_tree(_AbortingGraph(nodes, {}, {}, {}), nodes[0x10])

        game = {'pid': 123, 'creation': 456, 'path': str(Path(__file__).resolve())}

        class _BaseMockSession:
            module_base = 0x140000000
            build_id = BUILD_ID
            closed = False
            connection_failed = False
            command_id = 0
            def __init__(self):
                self.game = game
                self.events = []
            def begin(self, max_cmds, max_ms):
                self.events.append('begin')
            def end(self):
                self.events.append('end')
                return {'validated': True, 'identity_and_file_verified_at_end': True}

        def _fake_select_abort(io, base, *, gui_focus, cache):
            raise UIReadAborted()

        # Case A: session exposes discard() -> called instead of end()/end_retry(); cache preserved.
        class _DiscardSession(_BaseMockSession):
            def discard(self):
                self.events.append('discard')
            def end_retry(self):
                self.events.append('end_retry')

        cache = UISessionCache(0x140000000)
        cache.class_names[0x999] = 'MainMenuApp'
        sess_a = _DiscardSession()
        with patch('native.hubs.scaleform.focus._select_active_root', side_effect=_fake_select_abort):
            with self.assertRaises(UIReadAborted):
                read_active_ui_focus(sess_a, game=game, cache=cache)
        self.assertEqual(sess_a.events, ['begin', 'discard'])
        self.assertFalse(sess_a.connection_failed)
        self.assertEqual(cache.class_names[0x999], 'MainMenuApp')

        # Case B: no discard(), has end_retry() raising PacketAnchorChanged -> suppressed cleanly.
        class _EndRetrySession(_BaseMockSession):
            def end_retry(self):
                self.events.append('end_retry')
                raise PacketAnchorChanged(1)

        sess_b = _EndRetrySession()
        with patch('native.hubs.scaleform.focus._select_active_root', side_effect=_fake_select_abort):
            with self.assertRaises(UIReadAborted):
                read_active_ui_focus(sess_b, game=game, cache=cache)
        self.assertEqual(sess_b.events, ['begin', 'end_retry'])

        # Case C: only end() raising RuntimeError -> suppressed cleanly so UIReadAborted propagates.
        class _EndOnlySession(_BaseMockSession):
            def end(self):
                self.events.append('end')
                raise RuntimeError('anchor_changed')

        sess_c = _EndOnlySession()
        with patch('native.hubs.scaleform.focus._select_active_root', side_effect=_fake_select_abort):
            with self.assertRaises(UIReadAborted):
                read_active_ui_focus(sess_c, game=game, cache=cache)
        self.assertEqual(sess_c.events, ['begin', 'end'])

    def test_bulk_slot_caching_and_read_reference_fast_avoid_repeated_catalogs(self):
        import struct
        from native.hubs.scaleform.memory import (
            _read_field_fast,
            _read_number_field,
            _read_reference_fast,
            _read_string_field_fast,
        )

        buf = bytearray(0x2000)
        as3_addr = 0x200
        owner_slot = 0x100
        child_as3 = 0x800
        str_node = 0x900
        str_bytes = b'assets.HardpointsIcon'
        str_buf = 0x980
        struct.pack_into('<Q', buf, owner_slot, as3_addr)
        struct.pack_into('<B', buf, as3_addr + 0x100, 1)            # _isFocused = True
        struct.pack_into('<i', buf, as3_addr + 0x104, 7)            # _focusedIndex = 7
        struct.pack_into('<d', buf, as3_addr + 0x108, 0.75)         # _desired = 0.75
        struct.pack_into('<Q', buf, as3_addr + 0x110, child_as3)    # _content = child_as3
        struct.pack_into('<Q', buf, as3_addr + 0x118, str_node)     # _icon = str_node
        struct.pack_into('<Q', buf, str_node, str_buf)
        struct.pack_into('<I', buf, str_node + 32, len(str_bytes))
        buf[str_buf:str_buf + len(str_bytes)] = str_bytes

        catalog_calls = [0]
        read_calls = [0]

        class _MockIO:
            def read(self, addr, size, slot, owner, span):
                read_calls[0] += 1
                assert addr >= owner and addr + size <= owner + span
                return bytes(buf[addr:addr + size])

        class _MockDiscovery:
            def __init__(self):
                self.io = _MockIO()
                self.instances = {}
            def ensure_catalog(self, traits, as3):
                catalog_calls[0] += 1
                return {
                    'containers': [{
                        'slots': [
                            {'name': '_isFocused', 'storage': 'boolean', 'offset_or_index': 0x100},
                            {'name': '_focusedIndex', 'storage': 'int32', 'offset_or_index': 0x104},
                            {'name': '_desired', 'storage': 'number', 'offset_or_index': 0x108},
                            {'name': '_content', 'storage': 'reference_wrapper', 'offset_or_index': 0x110},
                            {'name': '_icon', 'storage': 'string_node', 'offset_or_index': 0x118},
                        ],
                    }],
                }
            def instance(self, s, slot, *, text=False):
                return {'as3': s, 'owner_slot': slot, 'traits': 0x2222, 'display': 0x999, 'text': text}

        cache = UISessionCache(0x140000000)
        item = {'as3': as3_addr, 'owner_slot': owner_slot, 'traits': 0x1111}

        g1 = _MockDiscovery()
        self.assertIs(_read_field_fast(g1, item, '_isFocused', 'boolean', cache), True)
        self.assertEqual(catalog_calls[0], 1)
        self.assertIn(0x1111, cache.cataloged_traits)

        # Every other field, reference, string, number, AND absent fields hit the bulk cache (0 extra catalogs!).
        g2 = _MockDiscovery()
        self.assertEqual(_read_field_fast(g2, item, '_focusedIndex', 'int32', cache), 7)
        self.assertEqual(_read_number_field(g2, item, '_desired', cache), 0.75)
        ref = _read_reference_fast(g2, item, '_content', cache)
        self.assertEqual(ref['as3'], child_as3)
        self.assertEqual(ref['owner_slot'], as3_addr + 0x110)
        self.assertEqual(_read_string_field_fast(g2, item, '_icon', cache), 'assets.HardpointsIcon')

        reads_before_absent = read_calls[0]
        self.assertIsNone(_read_field_fast(g2, item, '_nonExistentBool', 'boolean', cache))
        self.assertIsNone(_read_reference_fast(g2, item, '_nonExistentRef', cache))
        self.assertIsNone(_read_string_field_fast(g2, item, '_nonExistentStr', cache))
        self.assertEqual(read_calls[0], reads_before_absent, 'Absent fields on cataloged traits must issue 0 reads')
        self.assertEqual(catalog_calls[0], 1, 'ensure_catalog must only run once per traits per session')

    def test_fast_path_jumps_preserve_node_name_via_display_name_resolution(self):
        import struct

        # Simulate HelpPacket.display nodes (which do NOT have a 'name' key!) jumped to via
        # _mostRecentlyFocusedChild and _focusedChild.
        buf = bytearray(0x2000)
        def _wire_name(disp_addr, disp_slot, text):
            extra = disp_addr + 0x200
            str_node = disp_addr + 0x240
            str_buf = disp_addr + 0x280
            raw = text.encode('utf-8')
            struct.pack_into('<Q', buf, disp_slot, disp_addr)
            struct.pack_into('<Q', buf, disp_addr + 0x70, extra)
            struct.pack_into('<Q', buf, extra + 0x10, str_node)
            struct.pack_into('<Q', buf, str_node, str_buf)
            struct.pack_into('<I', buf, str_node + 32, len(raw))
            buf[str_buf:str_buf + len(raw)] = raw

        _wire_name(0x400, 0x100, 'filtersbtn')
        _wire_name(0x800, 0x110, 'galaxyMapbtn')

        class _MemIO:
            def read(self, addr, size, slot, owner, span):
                return bytes(buf[addr:addr + size])

        class _MenuWithString(_FakeMenu):
            def __init__(self, children_map, texts_map, io):
                super().__init__(children_map, texts_map)
                self._io = io
                self.nodes = {}
            def string(self, address, slot):
                hdr = self._io.read(address, 40, slot, address, 40)
                ptr, cnt = struct.unpack_from('<Q', hdr, 0)[0], struct.unpack_from('<I', hdr, 32)[0]
                return self._io.read(ptr, cnt, address, ptr, cnt).decode('utf-8') if cnt else ''

        # Note: nodes 0x400 and 0x800 deliberately omit 'name' (matching HelpPacket.display).
        nodes = {
            0x200: {'address': 0x200, 'owner_slot': 0x080, 'name': 'locationPanel', 'kind': 'container', 'own_visible': True},
            0x400: {'address': 0x400, 'owner_slot': 0x100, 'kind': 'container', 'own_visible': True},
            0x600: {'address': 0x600, 'owner_slot': 0x090, 'name': 'locationPanel', 'kind': 'container', 'own_visible': True},
            0x800: {'address': 0x800, 'owner_slot': 0x110, 'kind': 'container', 'own_visible': True},
        }
        as3 = {
            0x200: {'as3': 0x1200, 'traits': 1, 'owner_slot': 0x080, 'display': 0x200,
                    'class': 'core.components::VBox', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x400: {'as3': 0x1400, 'traits': 2, 'owner_slot': 0x100, 'display': 0x400,
                    'class': 'core.components::Button', 'values': {'_isFocused': True, '_enabled': True}},
            0x600: {'as3': 0x1600, 'traits': 3, 'owner_slot': 0x090, 'display': 0x600,
                    'class': 'deprecated.elite.components::VerticleScrollingList', 'values': {'_isFocused': False}},
            0x800: {'as3': 0x1800, 'traits': 2, 'owner_slot': 0x110, 'display': 0x800,
                    'class': 'core.components::Button', 'values': {'_isFocused': True, '_enabled': True}},
        }

        io = _MemIO()
        class _NameGraph(_FakeGraph):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.io = io
                self.menu = _MenuWithString({}, {}, io)

        # Fast path A (_mostRecentlyFocusedChild) -> resolves 'filtersbtn' -> CONTROL_FALLBACK_LABELS 'Filters'
        g_mrf = _NameGraph(nodes, as3, {}, {}, {(0x1200, '_mostRecentlyFocusedChild'): as3[0x400]})
        hit_a = _walk_focus_tree(g_mrf, nodes[0x200], root_class='CockpitExternalPanelApp')
        self.assertIsNotNone(hit_a)
        self.assertEqual(hit_a['control_name'], 'filtersbtn')
        snap_a = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp', screen_label='External Panel',
            section_name=hit_a['section_name'], section_label=hit_a['section_label'],
            popup_label=None, control_name=hit_a['control_name'], control_class=hit_a['control_class'],
            texts=hit_a['texts'],
        )
        self.assertIn('Filters', format_ui_focus(snap_a))

        # Fast path B (_focusedChild) -> resolves 'galaxyMapbtn' -> CONTROL_FALLBACK_LABELS '은하 지도'
        g_fc = _NameGraph(nodes, as3, {}, {}, {(0x1600, '_focusedChild'): as3[0x800]})
        hit_b = _walk_focus_tree(g_fc, nodes[0x600], root_class='CockpitExternalPanelApp')
        self.assertIsNotNone(hit_b)
        self.assertEqual(hit_b['control_name'], 'galaxyMapbtn')

    def test_find_icon_label_single_pass_bfs_and_precedence(self):
        # Generic *Icon fallback must run only ONE BFS over the button subtree (not two).
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': None, 'kind': 'container', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x2, 'name': None, 'kind': 'container', 'own_visible': True},
            0x21: {'address': 0x21, 'owner_slot': 0x3, 'name': None, 'kind': 'container', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10,
                   'class': 'core.components::VBox', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x20: {'as3': 0x200, 'traits': 2, 'owner_slot': 0x2, 'display': 0x20,
                   'class': 'core.components::Button', 'values': {'_isFocused': True, '_enabled': True}},
            0x21: {'as3': 0x210, 'traits': 3, 'owner_slot': 0x3, 'display': 0x21,
                   'class': 'PlayPauseIcon', 'values': {}},
        }
        icon_visits = [0]
        class _IconCountGraph(_FakeGraph):
            def from_display(self, addr, slot):
                if addr == 0x21:
                    icon_visits[0] += 1
                return super().from_display(addr, slot)

        g = _IconCountGraph(nodes, as3, {0x10: [nodes[0x20]], 0x20: [nodes[0x21]]}, {})
        hit = _walk_focus_tree(g, nodes[0x10])
        self.assertIsNotNone(hit)
        self.assertEqual(hit['texts'], ('Play Pause',))
        self.assertEqual(icon_visits[0], 1, 'Icon subtree must only be walked once (single-pass BFS)')

    def test_large_list_over_64_children_and_batched_menu_children(self):
        from native.collector.packet_session import Limits, PacketReads
        from native.hubs.scaleform.menu_packet import MenuPacket
        from native.tests.fixtures_scaleform import MemoryFixture

        # 1. MenuPacket.children with 90 children (>64) using read_batch.
        memory = MemoryFixture()
        parent = memory.node('bigList')
        child_addrs = [memory.node(f'item{i}') for i in range(90)]
        memory.set_children(parent, child_addrs)

        batch_calls = [0]
        serial_calls = [0]

        class _BatchMemory:
            module_base = memory.module_base
            supports_read_batch = True
            max_read_batch_items = 64
            max_read_batch_bytes = 32768
            max_read_batch_line_chars = 3960
            command_id = 0
            def read(self, *req):
                serial_calls[0] += 1
                return memory.read(*req)
            def read_batch(self, reqs):
                batch_calls[0] += 1
                return tuple(memory.read(*req) for req in reqs)

        limits = Limits(max_requests=4000, max_seconds=5.0, max_nodes=256, max_depth=16, max_children=256)
        io = PacketReads(_BatchMemory(), limits, emit=None)
        pkt = MenuPacket(io, memory.module_base, [])
        parent_node = {'address': parent, 'owner_slot': memory.stage + 0x110, 'parent': memory.stage,
                       'path': [], 'kind': 'container', 'name': 'bigList', 'own_visible': True}
        memory.pack(memory.stage + 0x110, '<Q', parent)
        children = pkt.children(parent_node)
        self.assertEqual(len(children), 90)
        self.assertEqual(children[0]['name'], 'item0')
        self.assertEqual(children[89]['name'], 'item89')
        self.assertGreater(batch_calls[0], 0, 'MenuPacket.children must use read_batch when supported')
        self.assertLess(batch_calls[0] + serial_calls[0], 30, '90 children must batch into <30 IPCs, not 540+')

        # 2. _walk_focus_tree finds row 75 (>64 and >48) even WITHOUT _focusedIndex.
        w_nodes = {0x01: {'address': 0x01, 'owner_slot': 0x1, 'name': 'list', 'kind': 'container', 'own_visible': True}}
        w_as3 = {0x01: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x01,
                        'class': 'core.components::List', 'values': {'_isFocused': False, '_isChildFocused': True}}}
        w_children = {0x01: []}
        w_texts = {}
        for i in range(90):
            r, t = 0x2000 + i * 2, 0x2001 + i * 2
            w_nodes[r] = {'address': r, 'owner_slot': r, 'name': f'row{i}', 'kind': 'container', 'own_visible': True}
            w_nodes[t] = {'address': t, 'owner_slot': t, 'name': 'labelField', 'kind': 'text', 'own_visible': True}
            w_children[0x01].append(w_nodes[r])
            w_children[r] = [w_nodes[t]]
            w_texts[t] = f'Commodity {i}'
            w_as3[r] = {'as3': 0x9000 + i, 'traits': 2, 'owner_slot': r, 'display': r,
                        'class': 'components.itemRenderers::Row', 'values': {'_isFocused': (i == 75)}}
        hit = _walk_focus_tree(_FakeGraph(w_nodes, w_as3, w_children, w_texts), w_nodes[0x01], depth=1)
        self.assertIsNotNone(hit)
        self.assertEqual(hit['texts'], ('Commodity 75',))

    def test_scheduler_discovery_recheck_false_halves_reads(self):
        from native.tests.test_ui_scheduler_discovery import DiscoveryMemory
        from native.hubs.scaleform.scheduler_discovery import UISchedulerDiscoveryError

        m_full = DiscoveryMemory()
        r_full = m_full.run(recheck=True)
        m_fast = DiscoveryMemory()
        r_fast = m_fast.run(recheck=False)

        self.assertEqual(r_fast['components'], r_full['components'])
        self.assertTrue(r_full['dependency_recheck']['complete'])
        self.assertFalse(r_fast['dependency_recheck']['complete'])
        self.assertEqual(r_fast['read_count'], r_fast['dependency_recheck']['unique_dependencies'])
        self.assertEqual(r_full['read_count'], 2 * r_fast['read_count'])

        with self.assertRaisesRegex(UISchedulerDiscoveryError, 'limits_invalid'):
            DiscoveryMemory().run(recheck=0)

    def test_help_packet_from_display_skips_redundant_s88_rereads_and_uses_read_batch(self):
        from native.collector.packet_session import Limits
        from native.hubs.scaleform.menu_packet import HelpPacket
        from native.collector.packet_session import WatchReads
        from native.tests.fixtures_scaleform import HelpMemory

        mem = HelpMemory()
        batch_calls = [0]
        serial_calls = [0]
        orig_read = mem.read

        class _BatchHelpSession:
            module_base = mem.module_base
            supports_read_batch = True
            max_read_batch_items = 64
            max_read_batch_bytes = 32768
            max_read_batch_line_chars = 3960
            command_id = 0
            def read(self, *req):
                serial_calls[0] += 1
                return orig_read(*req)
            def read_batch(self, reqs):
                batch_calls[0] += 1
                return tuple(orig_read(*req) for req in reqs)

        io = WatchReads(_BatchHelpSession(), Limits(), emit=None)
        pkt = HelpPacket(mem.plan, io, mem.module_base)
        root_as3 = int(mem.root_info['as3'], 0)
        item = pkt.from_display(mem.root, mem.stage + 0x110)
        self.assertEqual(item['as3'], root_as3)
        self.assertEqual(item['display'], mem.root)
        # Zero reads should use s + 0x88 as owner_slot (eliminates all 4 redundant re-reads).
        s88_reads = [r for r in mem.requests if r[2] == root_as3 + 0x88]
        self.assertEqual(s88_reads, [])
        # HIGH-1: vtable is verified before batching remaining fields on display and instance:
        # 1 serial (display vt) + 1 batch (+0x38/+0x6a) + 1 serial (bridge) + 1 serial (instance vt) + 1 batch (+0x28/+0x88) = 5 IPCs.
        self.assertEqual(batch_calls[0], 2)
        self.assertEqual(serial_calls[0], 3)
        self.assertEqual(batch_calls[0] + serial_calls[0], 5)

    def test_packet_reads_skips_utc_when_emit_is_noop(self):
        from unittest.mock import patch
        from native.collector.packet_session import Limits, PacketReads

        class _TinySession:
            command_id = 0
            def read(self, addr, size, slot, owner, span):
                return b'\x00' * size

        utc_calls = [0]
        def _count_utc():
            utc_calls[0] += 1
            return '2026-11-28T00:00:00+00:00'

        with patch('native.collector.packet_session.utc', side_effect=_count_utc):
            io_none = PacketReads(_TinySession(), Limits(), emit=None)
            io_none.read(0x100, 8, 0x80, 0x100, 0x10)
            io_lambda = PacketReads(_TinySession(), Limits(), emit=lambda record: None)
            io_lambda.read(0x100, 8, 0x80, 0x100, 0x10)
            self.assertEqual(utc_calls[0], 0, 'utc() must not be called when emit is None or no-op')

            log = []
            io_real = PacketReads(_TinySession(), Limits(), emit=log.append)
            io_real.read(0x100, 8, 0x80, 0x100, 0x10)
            self.assertEqual(utc_calls[0], 1)
            self.assertEqual([e['event'] for e in log], ['attempt', 'completed'])

    def test_session_cache_resource_classes_unified_and_bounded(self):
        cache = UISessionCache(0x140000000)
        cache.set_resource_class(0x1000, 'CockpitGaugePanelApp', 0xA000)
        self.assertEqual(cache.get_resource_class(0x1000), 'CockpitGaugePanelApp')
        self.assertEqual(cache.get_resource_class(0x1000, 0xA000), 'CockpitGaugePanelApp')
        # If the resource slot is recycled with a different root display address, cache misses safely.
        self.assertIsNone(cache.get_resource_class(0x1000, 0xB000))

        for i in range(UISessionCache.MAX_RESOURCE_CLASSES + 50):
            cache.set_resource_class(0x2000 + i * 8, f'App{i}', 0x3000 + i * 8)
        self.assertLessEqual(len(cache.resource_classes), UISessionCache.MAX_RESOURCE_CLASSES)
        self.assertIsNone(cache.get_resource_class(0x1000))

    def test_focused_index_scoping_does_not_scramble_unrelated_deep_descendants(self):
        # Outer HMenu has _focusedIndex=2, descends into a popup containing 4 buttons where Btn0 is focused.
        # Btn0 must be inspected FIRST (not Btn2!).
        nodes = {
            0x01: {'address': 0x01, 'owner_slot': 0x1, 'name': 'menu', 'kind': 'container', 'own_visible': True},
            0x02: {'address': 0x02, 'owner_slot': 0x2, 'name': 'popup', 'kind': 'container', 'own_visible': True},
            0x10: {'address': 0x10, 'owner_slot': 0x3, 'name': 'btn0', 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 0x4, 'name': 'labelField', 'kind': 'text', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x5, 'name': 'btn1', 'kind': 'container', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 0x6, 'name': 'btn2', 'kind': 'container', 'own_visible': True},
        }
        as3 = {
            0x01: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x01,
                   'class': 'core.components::HMenu', 'values': {'_isFocused': False, '_isChildFocused': True, '_focusedIndex': 2}},
            0x02: {'as3': 0x200, 'traits': 2, 'owner_slot': 0x2, 'display': 0x02,
                   'class': 'components::InfoPopup', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x10: {'as3': 0x300, 'traits': 3, 'owner_slot': 0x3, 'display': 0x10,
                   'class': 'core.components::Button', 'values': {'_isFocused': True, '_enabled': True}},
            0x20: {'as3': 0x310, 'traits': 3, 'owner_slot': 0x5, 'display': 0x20,
                   'class': 'core.components::Button', 'values': {'_isFocused': False}},
            0x30: {'as3': 0x320, 'traits': 3, 'owner_slot': 0x6, 'display': 0x30,
                   'class': 'core.components::Button', 'values': {'_isFocused': False}},
        }
        visited_btns = []
        class _BtnTraceGraph(_FakeGraph):
            def from_display(self, addr, slot):
                if addr in (0x10, 0x20, 0x30):
                    visited_btns.append(addr)
                return super().from_display(addr, slot)

        g = _BtnTraceGraph(
            nodes, as3,
            {0x01: [nodes[0x02]], 0x02: [nodes[0x10], nodes[0x20], nodes[0x30]], 0x10: [nodes[0x11]]},
            {0x11: 'Confirm'},
        )
        hit = _walk_focus_tree(g, nodes[0x01], depth=1)
        self.assertIsNotNone(hit)
        self.assertEqual(hit['texts'], ('Confirm',))
        self.assertEqual(visited_btns, [0x10], 'Popup children must be walked in natural order, not scrambled by outer _focusedIndex')

    def test_select_active_root_skips_rank5_and_station_apps_safely(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from native.hubs.scaleform.root_select import _select_active_root

        # Resources:
        # 0x1000 = CockpitGaugePanelApp (rank 5 HUD, primary)
        # 0x2000 = Outfitting3App (station_service, primary, open)
        # 0x3000 = CockpitExternalPanelApp (cockpit_panel, secondary, open)
        # 0x4000 = MainMenuApp (main_menu, primary, closed)
        res_info = {
            0x1000: ('CockpitGaugePanelApp', True, False),
            0x2000: ('Outfitting3App', True, False),
            0x3000: ('CockpitExternalPanelApp', True, False),
            0x4000: ('MainMenuApp', False, False),
        }
        probed = []

        def _fake_registry(*args, **kwargs):
            self.assertIs(kwargs.get('recheck'), False)
            return {'components': [{'manager': '0x5000', 'manager_owner_slot': '0x5010', 'component': '0x5100'}]}

        def _fake_resources(io, base, comp):
            return {
                'manager': '0x5000', 'settled': True,
                'resources': [
                    {'resource': '0x1000', 'node': '0x6000', 'target_mask_set': True},
                    {'resource': '0x2000', 'node': '0x6020', 'target_mask_set': True},
                    {'resource': '0x4000', 'node': '0x6040', 'target_mask_set': True},
                    {'resource': '0x3000', 'node': '0x6060', 'target_mask_set': False},
                ],
            }

        def _fake_chain(io, base, res, slot, mgr):
            probed.append(res)
            return {'root': hex(res + 0x100), 'root_owner_slot': hex(res + 0x110)}

        class _FakeDiscoveryPacket:
            def __init__(self, io, base):
                self.nodes = {}
            def from_display(self, root_addr, slot):
                res = root_addr - 0x100
                cls, is_open, is_closing = res_info[res]
                return {'as3': res + 0x200, 'traits': res, 'owner_slot': slot, 'display': root_addr,
                        'class': cls, 'values': {'isOpen': is_open, 'isClosing': is_closing}}
            def class_name(self, item):
                return item['class']
            def value(self, item, name, kind):
                return item['values'][name]

        cache = UISessionCache(0x140000000)
        for res, (cls, _, _) in res_info.items():
            cache.set_resource_class(res, cls, res + 0x100)
        io = SimpleNamespace(read=None, module_read=None, phase='discovery')

        with patch('native.hubs.scaleform.root_select.read_ui_scheduler_components', side_effect=_fake_registry), \
             patch('native.hubs.scaleform.root_select._read_registered_resources_fast', side_effect=_fake_resources), \
             patch('native.hubs.scaleform.root_select._read_resource_chain_fast', side_effect=_fake_chain), \
             patch('native.hubs.scaleform.root_select.DiscoveryPacket', _FakeDiscoveryPacket):
            # 1. gui_focus=2 (External cockpit panel): skips rank-5 HUD (0x1000) and Outfitting3App (0x2000),
            #    still checks MainMenuApp (0x4000) in primary, then finds CockpitExternalPanelApp (0x3000) in secondary.
            probed.clear()
            chosen = _select_active_root(io, 0x140000000, gui_focus=2, cache=cache)
            self.assertIsNotNone(chosen)
            self.assertEqual(chosen[1], 'CockpitExternalPanelApp')
            self.assertNotIn(0x1000, probed)
            self.assertNotIn(0x2000, probed)
            self.assertIn(0x4000, probed)

            # 2. gui_focus=5 (Starport Services): Outfitting3App IS selected, and rank-5 HUD (0x1000) is NOT probed!
            probed.clear()
            chosen_st = _select_active_root(io, 0x140000000, gui_focus=5, cache=cache)
            self.assertIsNotNone(chosen_st)
            self.assertEqual(chosen_st[1], 'Outfitting3App')
            self.assertNotIn(0x1000, probed)

    def test_read_registered_resources_fast_and_chain_fast_match_layout_and_batch(self):
        from native.collector.packet_session import Limits
        from native.collector.packet_session import WatchReads
        from native.hubs.scaleform.resources import (
            _read_registered_resources_fast,
            _read_resource_chain_fast,
        )
        from native.tests.fixtures_scaleform import GroupMemory, RegisteredOptionsMemory

        # 1. _read_registered_resources_fast skips gates (+0x478), metadata (+0x108), and
        #    redundant manager re-reads via resource+0x100, and uses span 0x3b0 + read_batch.
        gm = GroupMemory(4)
        batch_calls = [0]
        orig_read = gm.read

        class _BatchGroupSession:
            module_base = gm.base
            supports_read_batch = True
            max_read_batch_items = 64
            max_read_batch_bytes = 32768
            max_read_batch_line_chars = 3960
            command_id = 0
            def read(self, *req):
                return orig_read(*req)
            def read_batch(self, reqs):
                batch_calls[0] += 1
                return tuple(orig_read(*req) for req in reqs)

        io = WatchReads(_BatchGroupSession(), Limits(max_requests=2000, max_seconds=5.0), emit=None)
        res = _read_registered_resources_fast(io, gm.base, gm.descriptor)
        self.assertTrue(res['settled'])
        self.assertEqual([int(r['resource'], 0) for r in res['resources']], gm.resources)
        self.assertEqual([r['target_mask_set'] for r in res['resources']], [True, False, False, False])
        self.assertGreater(batch_calls[0], 0)
        # Zero reads of +0x478 gates, zero reads with owner_slot == resource + 0x100, all resource spans == 0x3b0.
        for addr, size, slot, owner, span in gm.requests:
            self.assertNotIn(slot, [r + 0x100 for r in gm.resources])
            if owner in gm.resources:
                self.assertEqual(span, 0x3b0)
                self.assertNotEqual(addr - owner, 0x478)

        # 2. _read_resource_chain_fast matches RegisteredResourceChain.chain on real byte fixture.
        rom = RegisteredOptionsMemory()
        rom_batches = [0]
        orig_rom_read = rom.read

        class _BatchRomSession:
            module_base = rom.module_base
            supports_read_batch = True
            max_read_batch_items = 64
            max_read_batch_bytes = 32768
            max_read_batch_line_chars = 3960
            command_id = 0
            def read(self, *req):
                return orig_rom_read(*req)
            def read_batch(self, reqs):
                rom_batches[0] += 1
                return tuple(orig_rom_read(*req) for req in reqs)

        io_rom = WatchReads(_BatchRomSession(), Limits(max_requests=2000, max_seconds=5.0), emit=None)
        chain = _read_resource_chain_fast(
            io_rom, rom.module_base, rom.resource, rom.button_nodes[0] + 16, rom.manager,
        )
        self.assertEqual(int(chain['root'], 0), rom.root)
        self.assertEqual(int(chain['root_owner_slot'], 0), rom.stage + 0x110)
        # HIGH-1: vtable is verified before reading deep fields on every hop; the 3 multi-field
        # hops (resource, script_root, root) each batch their post-vtable reads (3 batches).
        self.assertEqual(rom_batches[0], 3, 'Chain walk should verify each vtable then batch the 3 multi-field hops')

    def test_walk_focus_tree_skips_from_display_on_non_container_children(self):
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': 'panel', 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 0x2, 'name': None, 'kind': 'unknown', 'own_visible': None},
            0x12: {'address': 0x12, 'owner_slot': 0x3, 'name': 'heading', 'kind': 'text', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x4, 'name': 'okBtn', 'kind': 'container', 'own_visible': True},
            0x21: {'address': 0x21, 'owner_slot': 0x5, 'name': 'labelField', 'kind': 'text', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10,
                   'class': 'core.components::VBox', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x20: {'as3': 0x200, 'traits': 2, 'owner_slot': 0x4, 'display': 0x20,
                   'class': 'core.components::Button', 'values': {'_isFocused': True, '_enabled': True}},
        }
        probed_addrs = []

        class _StrictGraph(_FakeGraph):
            def from_display(self, addr, slot):
                probed_addrs.append(addr)
                if nodes[addr].get('kind') != 'container':
                    raise AssertionError(f'from_display called on non-container {hex(addr)}')
                return super().from_display(addr, slot)

        g = _StrictGraph(
            nodes, as3,
            {0x10: [nodes[0x11], nodes[0x12], nodes[0x20]], 0x20: [nodes[0x21]]},
            {0x12: 'Title', 0x21: 'Continue'},
        )
        hit = _walk_focus_tree(g, nodes[0x10], depth=1)
        self.assertIsNotNone(hit)
        self.assertEqual(hit['texts'], ('Continue',))
        self.assertEqual(probed_addrs, [0x10, 0x20])

    def test_help_packet_and_resource_chain_verify_vtable_before_deep_reads(self):
        import struct
        from native.collector.packet_session import Limits
        from native.hubs.scaleform.menu_packet import HelpPacket
        from native.collector.packet_session import WatchReads
        from native.hubs.scaleform.resources import _read_resource_chain_fast
        from native.tests.fixtures_scaleform import HelpMemory
        from native.tests.fixtures_scaleform import RegisteredOptionsMemory

        # 1. HelpPacket.display must NOT touch +0x38 or +0x6a when vtable is invalid.
        mem = HelpMemory()
        bad_disp = mem.alloc(0x10)
        bad_disp_slot = mem.alloc(8)
        mem.pack(bad_disp_slot, '<Q', bad_disp)
        mem.pack(bad_disp, '<Q', mem.module_base + 0xdeadbeef)

        seen_disp_offsets = []
        orig_read = mem.read

        class _TrackHelpSession:
            module_base = mem.module_base
            supports_read_batch = True
            max_read_batch_items = 64
            max_read_batch_bytes = 32768
            max_read_batch_line_chars = 3960
            command_id = 0
            def read(self, addr, size, slot, owner, span):
                if owner == bad_disp:
                    seen_disp_offsets.append(addr - owner)
                return orig_read(addr, size, slot, owner, span)
            def read_batch(self, reqs):
                out = []
                for req in reqs:
                    if req[3] == bad_disp:
                        seen_disp_offsets.append(req[0] - req[3])
                    out.append(orig_read(*req))
                return tuple(out)

        io = WatchReads(_TrackHelpSession(), Limits(), emit=None)
        pkt = HelpPacket(mem.plan, io, mem.module_base)
        with self.assertRaisesRegex(ValueError, '^display_type_unverified$'):
            pkt.display(bad_disp, bad_disp_slot)
        self.assertEqual(seen_disp_offsets, [0], 'Must only read vtable (+0) before rejecting display')

        # 2. HelpPacket.instance must NOT touch +0x28 or +0x88 when vtable is invalid.
        bad_inst = mem.alloc(0x10)
        bad_inst_slot = mem.alloc(8)
        mem.pack(bad_inst_slot, '<Q', bad_inst)
        mem.pack(bad_inst, '<Q', mem.module_base + 0xdeadc0de)
        seen_inst_offsets = []

        class _TrackInstSession(_TrackHelpSession):
            def read(self, addr, size, slot, owner, span):
                if owner == bad_inst:
                    seen_inst_offsets.append(addr - owner)
                return orig_read(addr, size, slot, owner, span)
            def read_batch(self, reqs):
                out = []
                for req in reqs:
                    if req[3] == bad_inst:
                        seen_inst_offsets.append(req[0] - req[3])
                    out.append(orig_read(*req))
                return tuple(out)

        io2 = WatchReads(_TrackInstSession(), Limits(), emit=None)
        pkt2 = HelpPacket(mem.plan, io2, mem.module_base)
        with self.assertRaisesRegex(ValueError, '^as3_instance_type_unverified$'):
            pkt2.instance(bad_inst, bad_inst_slot)
        self.assertEqual(seen_inst_offsets, [0], 'Must only read vtable (+0) before rejecting instance')

        # 3. _read_resource_chain_fast must NOT read deep offsets on bad script_root / stage / root vtable.
        for target_attr, expected_err in (
            ('script_root', 'script_root_vtable_unverified'),
            ('stage', 'registered_ui_stage_type_unknown'),
            ('root', 'container_vtable_unverified'),
        ):
            with self.subTest(bad_hop=target_attr):
                rom = RegisteredOptionsMemory()
                target_addr = getattr(rom, target_attr)
                rom.pack(target_addr, '<Q', rom.module_base + 0x1111111)
                seen_hop_offsets = []
                orig_rom = rom.read

                class _TrackRomSession:
                    module_base = rom.module_base
                    supports_read_batch = True
                    max_read_batch_items = 64
                    max_read_batch_bytes = 32768
                    max_read_batch_line_chars = 3960
                    command_id = 0
                    def read(self, addr, size, slot, owner, span):
                        if owner == target_addr:
                            seen_hop_offsets.append(addr - owner)
                        return orig_rom(addr, size, slot, owner, span)
                    def read_batch(self, reqs):
                        out = []
                        for req in reqs:
                            if req[3] == target_addr:
                                seen_hop_offsets.append(req[0] - req[3])
                            out.append(orig_rom(*req))
                        return tuple(out)

                io_rom = WatchReads(_TrackRomSession(), Limits(max_requests=2000, max_seconds=5.0), emit=None)
                with self.assertRaisesRegex(ValueError, f'^{expected_err}$'):
                    _read_resource_chain_fast(
                        io_rom, rom.module_base, rom.resource, rom.button_nodes[0] + 16, rom.manager,
                    )
                self.assertEqual(seen_hop_offsets, [0], f'Must not read deep offsets on bad {target_attr}')

    def test_resolve_slot_offset_does_not_poison_cache_on_transient_exception_and_falls_back_without_catalog(self):
        import struct
        from native.hubs.scaleform.memory import _read_field_fast, _read_reference_fast, _resolve_slot_offset

        # 1. Transient ensure_catalog error must NOT cache field_offsets[key] = None.
        attempts = [0]

        class _FlakyGraph:
            def ensure_catalog(self, traits, as3):
                attempts[0] += 1
                if attempts[0] == 1:
                    raise ValueError('transient_catalog_failure')
                return {
                    'containers': [{
                        'slots': [{'name': '_isFocused', 'storage': 'boolean', 'offset_or_index': 0x120}],
                    }],
                }

        cache = UISessionCache(0x140000000)
        item = {'as3': 0x500, 'owner_slot': 0x100, 'traits': 0x7777}
        self.assertIsNone(_resolve_slot_offset(_FlakyGraph(), item, '_isFocused', 'boolean', cache))
        self.assertNotIn((0x7777, '_isFocused', 'boolean'), cache.field_offsets)
        self.assertNotIn(0x7777, cache.cataloged_traits)
        self.assertEqual(_resolve_slot_offset(_FlakyGraph(), item, '_isFocused', 'boolean', cache), 0x120)
        self.assertEqual(attempts[0], 2)

        # 2. MED-3: graph with io + cache but NO ensure_catalog must fall through to value()/reference().
        class _NoCatalogGraph:
            def __init__(self):
                self.io = object()
            def instance(self, *args, **kwargs):
                raise AssertionError('must not use fast io path without ensure_catalog')
            def value(self, obj, name, kind):
                return True if (name, kind) == ('_isFocused', 'boolean') else None
            def reference(self, obj, name, *, text=False):
                return {'as3': 0x999, 'display': 0x888, 'text': text}

        nc_graph = _NoCatalogGraph()
        self.assertIs(_read_field_fast(nc_graph, item, '_isFocused', 'boolean', cache), True)
        ref = _read_reference_fast(nc_graph, item, '_content', cache)
        self.assertEqual(ref['as3'], 0x999)

        # 3. LOW-2: set_resource_class with root_addr=None pops stale resource_roots / resource_holders.
        cache.set_resource_class(0x3000, 'MainMenuApp', root_addr=0x3100, holder_addr=0x3200)
        self.assertEqual(cache.resource_roots.get(0x3000), 0x3100)
        self.assertEqual(cache.resource_holders.get(0x3000), 0x3200)
        cache.set_resource_class(0x3000, 'MainMenuApp', root_addr=None, holder_addr=None)
        self.assertNotIn(0x3000, cache.resource_roots)
        self.assertNotIn(0x3000, cache.resource_holders)

    def test_select_active_root_invalidates_on_lfh_holder_change_and_does_not_hide_option_screen_in_station(self):
        import struct
        from unittest.mock import patch
        from native.hubs.scaleform.root_select import _select_active_root

        # Resources:
        # 0x1000: originally CockpitGaugePanelApp (rank 5), later LFH-recycled into DialogBoxApp!
        # 0x2000: Outfitting3App (prio 2, station_service, open)
        # 0x3000: OptionScreen2App (prio 2, options, open)
        # 0x4000: CockpitExternalPanelApp (secondary, stays alive across ticks)
        # 0x9000: stale resource no longer in registry (must be pruned)
        holders = {0x1000: 0xA100, 0x2000: 0xA200, 0x3000: 0xA300, 0x4000: 0xA400}
        res_info = {
            0x1000: ('CockpitGaugePanelApp', True, False),
            0x2000: ('Outfitting3App', True, False),
            0x3000: ('OptionScreen2App', True, False),
            0x4000: ('CockpitExternalPanelApp', True, False),
        }
        probed = []
        holder_batch_calls = []

        class _HolderIO:
            phase = 'discovery'
            module_read = None
            def read(self, addr, size, slot, owner, span):
                assert addr == owner + 0x3a8 and size == 8
                return struct.pack('<Q', holders[owner])
            def read_many(self, keys):
                holder_batch_calls.append(tuple(k[3] for k in keys))
                return tuple(self.read(*k) for k in keys)

        def _fake_registry(*args, **kwargs):
            return {'components': [{'manager': '0x5000', 'manager_owner_slot': '0x5010', 'component': '0x5100'}]}

        def _fake_resources(io, base, comp):
            return {
                'manager': '0x5000', 'settled': True,
                'resources': [
                    {'resource': '0x1000', 'node': '0x6000', 'target_mask_set': True},
                    {'resource': '0x2000', 'node': '0x6020', 'target_mask_set': True},
                    {'resource': '0x3000', 'node': '0x6040', 'target_mask_set': True},
                    {'resource': '0x4000', 'node': '0x6060', 'target_mask_set': False},
                ],
            }

        def _fake_chain(io, base, res, slot, mgr):
            probed.append(res)
            return {
                'root': hex(res + 0x100),
                'root_owner_slot': hex(res + 0x110),
                'holder': hex(holders[res]),
            }

        class _FakeDiscoveryPacket:
            def __init__(self, io, base):
                self.nodes = {}
            def from_display(self, root_addr, slot):
                res = root_addr - 0x100
                cls, is_open, is_closing = res_info[res]
                return {'as3': res + 0x200, 'traits': res, 'owner_slot': slot, 'display': root_addr,
                        'class': cls, 'values': {'isOpen': is_open, 'isClosing': is_closing}}
            def class_name(self, item):
                return item['class']
            def value(self, item, name, kind):
                return item['values'][name]

        io = _HolderIO()

        with patch('native.hubs.scaleform.root_select.read_ui_scheduler_components', side_effect=_fake_registry), \
             patch('native.hubs.scaleform.root_select._read_registered_resources_fast', side_effect=_fake_resources), \
             patch('native.hubs.scaleform.root_select._read_resource_chain_fast', side_effect=_fake_chain), \
             patch('native.hubs.scaleform.root_select.DiscoveryPacket', _FakeDiscoveryPacket):

            # Case 1: gui_focus == 5, Outfitting3App is last_active_root_class AND open,
            # OptionScreen2App is ALSO open (both cached AND unseen cases) -> OptionScreen2App MUST win!
            for options_cached in (True, False):
                with self.subTest(options_cached=options_cached):
                    cache = UISessionCache(0x140000000)
                    cache.last_active_root_class = 'Outfitting3App'
                    cache.set_resource_class(0x1000, 'CockpitGaugePanelApp', 0x1100, holder_addr=0xA100)
                    cache.set_resource_class(0x2000, 'Outfitting3App', 0x2100, holder_addr=0xA200)
                    if options_cached:
                        cache.set_resource_class(0x3000, 'OptionScreen2App', 0x3100, holder_addr=0xA300)
                    cache.set_resource_class(0x4000, 'CockpitExternalPanelApp', 0x4100, holder_addr=0xA400)
                    cache.set_resource_class(0x9000, 'OldUnloadedApp', 0x9100, holder_addr=0xA900)
                    probed.clear()
                    holder_batch_calls.clear()

                    chosen = _select_active_root(io, 0x140000000, gui_focus=5, cache=cache)
                    self.assertIsNotNone(chosen)
                    self.assertEqual(chosen[1], 'OptionScreen2App')
                    # Stale 0x9000 pruned, but secondary 0x4000 retained!
                    self.assertNotIn(0x9000, cache.resource_classes)
                    self.assertIn(0x4000, cache.resource_classes)
                    # Holder check ran in ONE batched read_many call across cached primary rows.
                    self.assertEqual(len(holder_batch_calls), 1)
                    self.assertNotIn(0x1000, probed, 'Unchanged rank-5 HUD must not be chain-probed')

            # Case 2: LFH recycling! 0x1000 was cached as rank-5 CockpitGaugePanelApp (holder 0xA100),
            # now holder changes to 0xB100 and 0x1000 is recycled as open DialogBoxApp.
            cache = UISessionCache(0x140000000)
            cache.last_active_root_class = 'Outfitting3App'
            cache.set_resource_class(0x1000, 'CockpitGaugePanelApp', 0x1100, holder_addr=0xA100)
            cache.set_resource_class(0x2000, 'Outfitting3App', 0x2100, holder_addr=0xA200)
            cache.set_resource_class(0x3000, 'OptionScreen2App', 0x3100, holder_addr=0xA300)
            cache.set_resource_class(0x4000, 'CockpitExternalPanelApp', 0x4100, holder_addr=0xA400)
            # Pre-populate trait caches that MUST be invalidated on holder change.
            cache.class_names[0x1000] = 'CockpitGaugePanelApp'
            cache.field_offsets[(0x1000, 'isOpen', 'boolean')] = 0x188
            cache.cataloged_traits.add(0x1000)

            holders[0x1000] = 0xB100
            res_info[0x1000] = ('DialogBoxApp', True, False)
            res_info[0x3000] = ('OptionScreen2App', False, False)
            probed.clear()

            chosen = _select_active_root(io, 0x140000000, gui_focus=5, cache=cache)
            self.assertIsNotNone(chosen)
            self.assertEqual(chosen[1], 'DialogBoxApp', 'Recycled 0x1000 must be re-probed and win with prio 0')
            self.assertIn(0x1000, probed)
            self.assertEqual(cache.resource_classes[0x1000], 'DialogBoxApp')
            self.assertEqual(cache.resource_holders[0x1000], 0xB100)
            self.assertNotIn((0x1000, 'isOpen', 'boolean'), cache.field_offsets)
            self.assertNotIn(0x1000, cache.cataloged_traits)
            self.assertEqual(cache.class_names.get(0x1000), 'DialogBoxApp')

    def test_menu_packet_children_does_not_leak_partial_nodes_when_wave2_fails(self):
        from native.collector.packet_session import Limits, PacketReads
        from native.hubs.scaleform.menu_packet import MenuPacket
        from native.tests.fixtures_scaleform import MemoryFixture

        memory = MemoryFixture()
        parent = memory.node('parentList')
        c0 = memory.node('child0')
        c1 = memory.node('child1')
        c2 = memory.node('child2')
        memory.set_children(parent, [c0, c1, c2])
        # Corrupt c1's parent backlink so Wave 2 fails with display_parent_backlink_mismatch.
        memory.pack(c1 + 0x38, '<Q', 0xdeadbeef)

        class _BatchMem:
            module_base = memory.module_base
            supports_read_batch = True
            max_read_batch_items = 64
            max_read_batch_bytes = 32768
            max_read_batch_line_chars = 3960
            command_id = 0
            def read(self, *req):
                return memory.read(*req)
            def read_batch(self, reqs):
                return tuple(memory.read(*req) for req in reqs)

        io = PacketReads(_BatchMem(), Limits(max_requests=2000, max_seconds=5.0), emit=None)
        pkt = MenuPacket(io, memory.module_base, [])
        memory.pack(memory.stage + 0x110, '<Q', parent)
        parent_node = {'address': parent, 'owner_slot': memory.stage + 0x110, 'parent': memory.stage,
                       'path': [], 'kind': 'container', 'name': 'parentList', 'own_visible': True}
        with self.assertRaisesRegex(ValueError, '^display_parent_backlink_mismatch$'):
            pkt.children(parent_node)
        for addr in (c0, c1, c2):
            self.assertNotIn(addr, pkt.nodes, 'Wave 2 failure must not leak half-initialized nodes')
        self.assertNotIn('children', parent_node)

    def test_is_noop_emit_rejects_bound_methods_kwonly_and_special_callables(self):
        from native.collector.packet_session import _is_noop_emit, _noop_emit

        class _ZeroArgHolder:
            def zero_arg(self):
                return None

        def _req_kwonly(_record, *, required):
            return None

        def _varargs(*_args):
            return None

        def _varkw(_record, **_kw):
            return None

        async def _coro(_record):
            return None

        def _plain_noop(_record):
            return None

        self.assertTrue(_is_noop_emit(None))
        self.assertTrue(_is_noop_emit(_noop_emit))
        self.assertTrue(_is_noop_emit(lambda r: None))
        self.assertTrue(_is_noop_emit(_plain_noop))

        self.assertFalse(_is_noop_emit(_ZeroArgHolder().zero_arg))
        self.assertFalse(_is_noop_emit(_req_kwonly))
        self.assertFalse(_is_noop_emit(_varargs))
        self.assertFalse(_is_noop_emit(_varkw))
        self.assertFalse(_is_noop_emit(_coro))

    def test_readers_discard_packet_on_non_abort_exceptions(self):
        from pathlib import Path
        from unittest.mock import patch
        from native.hubs.scaleform.constants import BUILD_ID
        from native.hubs.scaleform.hud.compass import read_compass_state
        from native.hubs.scaleform.hud.telemetry import read_hud_telemetry
        from native.hubs.scaleform.focus import read_active_ui_focus

        game = {'pid': 123, 'creation': 456, 'path': str(Path(__file__).resolve())}

        class _DiscardTrackingSession:
            module_base = 0x140000000
            build_id = BUILD_ID
            closed = False
            connection_failed = False
            command_id = 0
            def __init__(self):
                self.game = game
                self.events = []
            def begin(self, max_cmds, max_ms):
                self.events.append('begin')
            def discard(self):
                self.events.append('discard')
            def end_retry(self):
                self.events.append('end_retry')
                raise AssertionError('end_retry must not be called when packet failed')

        # 1. read_active_ui_focus calls discard() on ordinary ValueError (e.g. budget exceeded).
        sess1 = _DiscardTrackingSession()
        with patch('native.hubs.scaleform.focus._select_active_root', side_effect=ValueError('request_budget_exceeded')):
            with self.assertRaisesRegex(ValueError, '^request_budget_exceeded$'):
                read_active_ui_focus(sess1, game=game)
        self.assertEqual(sess1.events, ['begin', 'discard'])

        # 2. read_hud_telemetry calls discard() on exception.
        sess2 = _DiscardTrackingSession()
        with patch('native.hubs.scaleform.hud.telemetry.read_ui_scheduler_components', side_effect=ValueError('hud_boom')):
            with self.assertRaisesRegex(ValueError, '^hud_boom$'):
                read_hud_telemetry(sess2, game=game)
        self.assertEqual(sess2.events, ['begin', 'discard'])

        # 3. read_compass_state calls discard() on exception.
        sess3 = _DiscardTrackingSession()
        with patch('native.hubs.scaleform.hud.compass.read_ui_scheduler_components', side_effect=ValueError('compass_boom')):
            with self.assertRaisesRegex(ValueError, '^compass_boom$'):
                read_compass_state(sess3, game=game)
        self.assertEqual(sess3.events, ['begin', 'discard'])

    def test_structured_texts_pair_table_rows_two_columns_and_flat_pairs(self):
        from native.hubs.scaleform.dom import _collect_structured_texts

        # 1. StatusSubPanel HWrapBox with Heading + TableRow (info before label in display list!)
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 1, 'name': None, 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 2, 'name': None, 'kind': 'container', 'own_visible': True},
            0x12: {'address': 0x12, 'owner_slot': 3, 'name': 'label', 'kind': 'text', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 4, 'name': None, 'kind': 'container', 'own_visible': True},
            0x21: {'address': 0x21, 'owner_slot': 5, 'name': 'info', 'kind': 'text', 'own_visible': True},
            0x22: {'address': 0x22, 'owner_slot': 6, 'name': 'label', 'kind': 'text', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 7, 'name': None, 'kind': 'container', 'own_visible': True},
            0x31: {'address': 0x31, 'owner_slot': 8, 'name': 'info', 'kind': 'text', 'own_visible': True},
            0x32: {'address': 0x32, 'owner_slot': 9, 'name': 'label', 'kind': 'text', 'own_visible': True},
            0x40: {'address': 0x40, 'owner_slot': 10, 'name': None, 'kind': 'container', 'own_visible': True},
            0x41: {'address': 0x41, 'owner_slot': 11, 'name': 'info', 'kind': 'text', 'own_visible': True},
            0x42: {'address': 0x42, 'owner_slot': 12, 'name': 'label', 'kind': 'text', 'own_visible': True},
        }
        objects = {
            0x10: {'as3': 0x110, 'traits': 1, 'owner_slot': 1, 'display': 0x10, 'class': 'core.components::HWrapBox', 'values': {'_isFocused': True}},
            0x11: {'as3': 0x111, 'traits': 2, 'owner_slot': 2, 'display': 0x11, 'class': 'components.status::Heading', 'values': {}},
            0x20: {'as3': 0x120, 'traits': 3, 'owner_slot': 4, 'display': 0x20, 'class': 'components.status::TableRow', 'values': {}},
            0x30: {'as3': 0x130, 'traits': 3, 'owner_slot': 7, 'display': 0x30, 'class': 'components.status::TableRow', 'values': {}},
            0x40: {'as3': 0x140, 'traits': 3, 'owner_slot': 10, 'display': 0x40, 'class': 'components.status::TableRow', 'values': {}},
        }
        children = {
            0x10: [nodes[0x11], nodes[0x20], nodes[0x30], nodes[0x40]],
            0x11: [nodes[0x12]],
            0x20: [nodes[0x21], nodes[0x22]],
            0x30: [nodes[0x31], nodes[0x32]],
            0x40: [nodes[0x41], nodes[0x42]],
        }
        texts = {
            0x12: 'Jump Range',
            0x21: '13.63Ly', 0x22: 'Current',
            0x31: '13.97Ly', 0x32: 'Unladen',
            0x41: '108', 0x42: 'Armour Health',
        }
        graph = _FakeGraph(nodes, objects, children, texts)
        hit = _walk_focus_tree(graph, nodes[0x10], root_class='CockpitInternalPanelApp')
        self.assertIsNotNone(hit)
        self.assertEqual(
            hit['texts'],
            ('Jump Range', 'Current: 13.63Ly', 'Unladen: 13.97Ly', 'Armour Health: 108'),
        )

        # 2. Two-column sibling layout (leftVBox of labels, rightVBox of values)
        nodes2 = {
            0x100: {'address': 0x100, 'owner_slot': 1, 'name': 'cols', 'kind': 'container', 'own_visible': True},
            0x110: {'address': 0x110, 'owner_slot': 2, 'name': 'left', 'kind': 'container', 'own_visible': True},
            0x111: {'address': 0x111, 'owner_slot': 3, 'name': None, 'kind': 'text', 'own_visible': True},
            0x112: {'address': 0x112, 'owner_slot': 4, 'name': None, 'kind': 'text', 'own_visible': True},
            0x113: {'address': 0x113, 'owner_slot': 5, 'name': None, 'kind': 'text', 'own_visible': True},
            0x120: {'address': 0x120, 'owner_slot': 6, 'name': 'right', 'kind': 'container', 'own_visible': True},
            0x121: {'address': 0x121, 'owner_slot': 7, 'name': None, 'kind': 'text', 'own_visible': True},
            0x122: {'address': 0x122, 'owner_slot': 8, 'name': None, 'kind': 'text', 'own_visible': True},
            0x123: {'address': 0x123, 'owner_slot': 9, 'name': None, 'kind': 'text', 'own_visible': True},
        }
        g2 = _FakeGraph(
            nodes2, {},
            {
                0x100: [nodes2[0x110], nodes2[0x120]],
                0x110: [nodes2[0x111], nodes2[0x112], nodes2[0x113]],
                0x120: [nodes2[0x121], nodes2[0x122], nodes2[0x123]],
            },
            {
                0x111: 'Dockable Ports', 0x112: 'Population', 0x113: 'Security Level',
                0x121: '2', 0x122: '150,000', 0x123: 'High Security',
            },
        )
        col_texts, _ = _collect_structured_texts(g2, nodes2[0x100])
        self.assertEqual(
            col_texts,
            ('Dockable Ports: 2', 'Population: 150,000', 'Security Level: High Security'),
        )

        # 3. Flat alternating (valueField, labelField) pairs (like loadoutStats)
        nodes3 = {
            0x200: {'address': 0x200, 'owner_slot': 1, 'name': 'statsLeft', 'kind': 'container', 'own_visible': True},
            0x201: {'address': 0x201, 'owner_slot': 2, 'name': 'valueField', 'kind': 'text', 'own_visible': True},
            0x202: {'address': 0x202, 'owner_slot': 3, 'name': 'labelField', 'kind': 'text', 'own_visible': True},
            0x203: {'address': 0x203, 'owner_slot': 4, 'name': 'valueField', 'kind': 'text', 'own_visible': True},
            0x204: {'address': 0x204, 'owner_slot': 5, 'name': 'labelField', 'kind': 'text', 'own_visible': True},
        }
        g3 = _FakeGraph(
            nodes3, {},
            {0x200: [nodes3[0x201], nodes3[0x202], nodes3[0x203], nodes3[0x204]]},
            {0x201: '13.63Ly', 0x202: 'Jump Range', 0x203: '5.2 MW', 0x204: 'Power'},
        )
        flat_texts, _ = _collect_structured_texts(g3, nodes3[0x200])
        self.assertEqual(flat_texts, ('Jump Range: 13.63Ly', 'Power: 5.2 MW'))

    def test_outfitting_shop_item_reads_slot_compatibility_credits_and_specs(self):
        from native.hubs.scaleform.screens.outfitting_helpers import _format_outfitting_compatibility

        # Compatibility helper checks across fit/oversized/undersized/insufficient/warning
        self.assertEqual(
            _format_outfitting_compatibility('2C', slot_size=2, cost_text='64,090 Cr', credits_text='65,000 Cr', cost_desc='Cost'),
            ('장착 가능 (슬롯 2)',),
        )
        self.assertEqual(
            _format_outfitting_compatibility('3D', slot_size=2, cost_text='18,812 Cr', credits_text='65,000 Cr', cost_desc='Cost'),
            ('장착 불가 (슬롯 2 초과)',),
        )
        self.assertEqual(
            _format_outfitting_compatibility('1C', slot_size=2, cost_text='1,978 Cr', credits_text='65,000 Cr'),
            ('장착 가능 (소형, 슬롯 2)',),
        )
        self.assertEqual(
            _format_outfitting_compatibility(
                '2A', slot_size=2, cost_text='160,000 Cr', credits_text='65,000 Cr',
                cost_desc='Exceeds maximum hull mass',
            ),
            ('장착 가능 (슬롯 2)', '크레딧 부족', 'Exceeds maximum hull mass'),
        )

        # Full ShopBrowserScreen tree with selectedSlotInfo + infoBox + itemStatsScrollPane
        nodes = {
            0x01: {'address': 0x01, 'owner_slot': 1, 'name': 'shopBrowserScreen', 'kind': 'container', 'own_visible': True},
            0x02: {'address': 0x02, 'owner_slot': 2, 'name': 'mainArea', 'kind': 'container', 'own_visible': True},
            0x10: {'address': 0x10, 'owner_slot': 3, 'name': 'leftBox', 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 4, 'name': None, 'kind': 'container', 'own_visible': True},
            0x12: {'address': 0x12, 'owner_slot': 5, 'name': None, 'kind': 'text', 'own_visible': True},
            0x13: {'address': 0x13, 'owner_slot': 6, 'name': None, 'kind': 'text', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 7, 'name': 'rightBox', 'kind': 'container', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 8, 'name': 'selectedSlotInfo', 'kind': 'container', 'own_visible': True},
            0x31: {'address': 0x31, 'owner_slot': 9, 'name': 'slotSizeLabel', 'kind': 'container', 'own_visible': True},
            0x33: {'address': 0x33, 'owner_slot': 22, 'name': 'textField', 'kind': 'text', 'own_visible': True},
            0x32: {'address': 0x32, 'owner_slot': 10, 'name': 'creditsValue', 'kind': 'container', 'own_visible': True},
            0x34: {'address': 0x34, 'owner_slot': 23, 'name': 'textField', 'kind': 'text', 'own_visible': True},
            0x40: {'address': 0x40, 'owner_slot': 11, 'name': 'infoBox', 'kind': 'container', 'own_visible': True},
            0x41: {'address': 0x41, 'owner_slot': 12, 'name': 'itemCost', 'kind': 'container', 'own_visible': True},
            0x42: {'address': 0x42, 'owner_slot': 13, 'name': 'costLabel', 'kind': 'container', 'own_visible': True},
            0x44: {'address': 0x44, 'owner_slot': 24, 'name': 'textField', 'kind': 'text', 'own_visible': True},
            0x43: {'address': 0x43, 'owner_slot': 14, 'name': 'descriptionLabel', 'kind': 'container', 'own_visible': True},
            0x45: {'address': 0x45, 'owner_slot': 25, 'name': 'textField', 'kind': 'text', 'own_visible': True},
            0x50: {'address': 0x50, 'owner_slot': 15, 'name': 'itemStatsScrollPane', 'kind': 'container', 'own_visible': True},
            0x51: {'address': 0x51, 'owner_slot': 16, 'name': None, 'kind': 'container', 'own_visible': True},
            0x52: {'address': 0x52, 'owner_slot': 17, 'name': 'info', 'kind': 'text', 'own_visible': True},
            0x53: {'address': 0x53, 'owner_slot': 18, 'name': 'label', 'kind': 'text', 'own_visible': True},
            0x54: {'address': 0x54, 'owner_slot': 19, 'name': None, 'kind': 'container', 'own_visible': True},
            0x55: {'address': 0x55, 'owner_slot': 20, 'name': 'info', 'kind': 'text', 'own_visible': True},
            0x56: {'address': 0x56, 'owner_slot': 21, 'name': 'label', 'kind': 'text', 'own_visible': True},
        }
        objects = {
            0x01: {'as3': 0x101, 'traits': 1, 'owner_slot': 1, 'display': 0x01, 'class': 'screens::ShopBrowserScreen', 'values': {'_isChildFocused': True}},
            0x02: {'as3': 0x102, 'traits': 2, 'owner_slot': 2, 'display': 0x02, 'class': 'core.components::HBox', 'values': {'_isChildFocused': True}},
            0x10: {'as3': 0x110, 'traits': 3, 'owner_slot': 3, 'display': 0x10, 'class': 'core.components::VBox', 'values': {'_isChildFocused': True}},
            0x11: {'as3': 0x111, 'traits': 4, 'owner_slot': 4, 'display': 0x11, 'class': 'itemRenderers::ShopItem', 'values': {'_isFocused': True, '_enabled': True}},
            0x20: {'as3': 0x120, 'traits': 3, 'owner_slot': 7, 'display': 0x20, 'class': 'core.components::VBox', 'values': {'_isFocused': False, '_isChildFocused': False}},
            0x30: {'as3': 0x130, 'traits': 5, 'owner_slot': 8, 'display': 0x30, 'class': 'components::SelectedSlotInfo', 'own_visible': True, 'values': {}, 'refs': {'slotSizeLabel': 0x31, 'creditsValue': 0x32}},
            0x31: {'as3': 0x131, 'traits': 6, 'owner_slot': 9, 'display': 0x31, 'class': 'core.components::Label', 'own_visible': True, 'values': {}},
            0x32: {'as3': 0x132, 'traits': 6, 'owner_slot': 10, 'display': 0x32, 'class': 'core.components::Label', 'own_visible': True, 'values': {}},
            0x40: {'as3': 0x140, 'traits': 7, 'owner_slot': 11, 'display': 0x40, 'class': 'components::ShopItemDetailsPanel', 'own_visible': True, 'values': {}, 'refs': {'itemCost': 0x41, 'itemStatsScrollPane': 0x50}},
            0x41: {'as3': 0x141, 'traits': 8, 'owner_slot': 12, 'display': 0x41, 'class': 'components::ItemCost', 'own_visible': True, 'values': {}, 'refs': {'costLabel': 0x42, 'descriptionLabel': 0x43}},
            0x42: {'as3': 0x142, 'traits': 6, 'owner_slot': 13, 'display': 0x42, 'class': 'core.components::Label', 'own_visible': True, 'values': {}},
            0x43: {'as3': 0x143, 'traits': 6, 'owner_slot': 14, 'display': 0x43, 'class': 'core.components::Label', 'own_visible': True, 'values': {}},
            0x50: {'as3': 0x150, 'traits': 9, 'owner_slot': 15, 'display': 0x50, 'class': 'core.components::ScrollPane', 'own_visible': True, 'values': {}},
        }
        children = {
            0x01: [nodes[0x02]],
            0x02: [nodes[0x10], nodes[0x20]],
            0x10: [nodes[0x11]],
            0x11: [nodes[0x12], nodes[0x13]],
            0x20: [nodes[0x30], nodes[0x40]],
            0x30: [nodes[0x31], nodes[0x32]],
            0x31: [nodes[0x33]],
            0x32: [nodes[0x34]],
            0x40: [nodes[0x41], nodes[0x50]],
            0x42: [nodes[0x44]],
            0x43: [nodes[0x45]],
            0x50: [nodes[0x51], nodes[0x54]],
            0x51: [nodes[0x52], nodes[0x53]],
            0x54: [nodes[0x55], nodes[0x56]],
        }
        texts = {
            0x12: 'Frame Shift Drive', 0x13: '3D',
            0x33: '2', 0x34: '50,000 Cr',
            0x44: '18,812 Cr', 0x45: 'Cost',
            0x52: '2.0 T', 0x53: 'Mass',
            0x55: '90 T', 0x56: 'Optimal Mass',
        }

        class _OutfGraph(_FakeGraph):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.nodes = nodes
            def reference(self, item, name, *, text=False):
                ref_addr = item.get('refs', {}).get(name)
                if ref_addr is None:
                    raise KeyError(name)
                return objects[ref_addr]

        graph = _OutfGraph(nodes, objects, children, texts)
        hit = _walk_focus_tree(graph, nodes[0x01], root_class='Outfitting3App')
        self.assertIsNotNone(hit)
        self.assertEqual(hit['texts'], ('3D', 'Frame Shift Drive', '18,812 Cr', '장착 불가 (슬롯 2 초과)'))
        self.assertEqual(hit['description'], '스펙: Mass: 2.0 T, Optimal Mass: 90 T')

        # Also test child-node fallback for selectedSlotInfo when AS3 refs are absent
        objects[0x30]['refs'] = {}
        texts[0x13] = '2C'
        texts[0x44] = '64,090 Cr'
        hit2 = _walk_focus_tree(graph, nodes[0x01], root_class='Outfitting3App')
        self.assertIsNotNone(hit2)
        self.assertEqual(hit2['texts'], ('2C', 'Frame Shift Drive', '64,090 Cr', '장착 가능 (슬롯 2)', '크레딧 부족'))
        self.assertEqual(hit2['description'], '스펙: Mass: 2.0 T, Optimal Mass: 90 T')

        # ItemSlot in Outfitting3App also surfaces specs of currently fitted module when infoBox has itemStatsScrollPane
        objects[0x11]['class'] = 'itemRenderers::ItemSlot'
        texts[0x12] = 'Class'
        texts[0x13] = '2'
        hit_slot = _walk_focus_tree(graph, nodes[0x01], root_class='Outfitting3App')
        self.assertIsNotNone(hit_slot)
        self.assertEqual(hit_slot['texts'], ('Class 2',))
        self.assertEqual(hit_slot['description'], '스펙: Mass: 2.0 T, Optimal Mass: 90 T')

    def test_station_menu2_unavailable_services_use_selectable_and_status_panel_notification(self):
        # 1. DSStationButton (Outfitting) via StatusPanel buttonNameLabel + notificationLabel refs + _selectable=False
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 1, 'name': 'statusPanel', 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 2, 'name': 'buttonNameLabel', 'kind': 'container', 'own_visible': True},
            0x12: {'address': 0x12, 'owner_slot': 3, 'name': '', 'kind': 'text', 'own_visible': True},
            0x13: {'address': 0x13, 'owner_slot': 4, 'name': 'notificationLabel', 'kind': 'container', 'own_visible': True},
            0x14: {'address': 0x14, 'owner_slot': 5, 'name': '', 'kind': 'text', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 6, 'name': 'shipStatusContainer', 'kind': 'container', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 7, 'name': None, 'kind': 'container', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 1, 'display': 0x10, 'class': 'components::StatusPanel', 'own_visible': True,
                   'values': {'_isFocused': False, '_isChildFocused': True}},
            0x11: {'as3': 0x110, 'traits': 2, 'owner_slot': 2, 'display': 0x11, 'class': 'core.components::Label', 'own_visible': True, 'values': {}},
            0x13: {'as3': 0x130, 'traits': 2, 'owner_slot': 4, 'display': 0x13, 'class': 'core.components::Label', 'own_visible': True, 'values': {}},
            0x20: {'as3': 0x200, 'traits': 3, 'owner_slot': 6, 'display': 0x20, 'class': 'core.components::VBox', 'own_visible': True,
                   'values': {'_isFocused': False, '_isChildFocused': True}},
            0x30: {'as3': 0x300, 'traits': 4, 'owner_slot': 7, 'display': 0x30,
                   'class': 'stationservices.components.ItemRenderers::DSStationButton', 'own_visible': True,
                   'values': {'_isFocused': True, '_enabled': True, '_selectable': False}},
        }
        children = {
            0x10: [nodes[0x20]],
            0x11: [nodes[0x12]],
            0x13: [nodes[0x14]],
            0x20: [nodes[0x11], nodes[0x13], nodes[0x30]],
            0x30: [],
        }
        texts = {0x12: 'Outfitting\r', 0x14: 'Unavailable'}
        refs = {
            (0x100, 'buttonNameLabel'): as3[0x11],
            (0x100, 'notificationLabel'): as3[0x13],
        }
        g = _FakeGraph(nodes, as3, children, texts, refs_map=refs)
        hit = _walk_focus_tree(g, nodes[0x10], root_class='StationMenu2App')
        self.assertIsNotNone(hit)
        self.assertEqual(hit['texts'], ('Outfitting',))
        self.assertIs(hit['enabled'], False)
        snap = UIFocusSnapshot(
            screen_kind='station_service', root_class='StationMenu2App', screen_label='정거장 서비스',
            section_name=hit['section_name'], section_label=hit['section_label'],
            popup_label=hit['popup_label'], control_name=hit['control_name'],
            control_class=hit['control_class'], texts=hit['texts'],
            description=hit['description'], focused_index=hit['focused_index'],
            enabled=hit['enabled'],
        )
        self.assertEqual(format_ui_focus(snap), '정거장 서비스, Outfitting, 사용할 수 없음')

        # 2. Specific reason notice in notificationLabel is preserved alongside '사용할 수 없음'
        texts[0x12] = 'Remote Workshop\r'
        texts[0x14] = 'No Pinned Blueprints'
        hit_rw = _walk_focus_tree(g, nodes[0x10], root_class='StationMenu2App')
        self.assertEqual(hit_rw['texts'], ('Remote Workshop', 'No Pinned Blueprints'))
        self.assertIs(hit_rw['enabled'], False)
        snap_rw = UIFocusSnapshot(
            screen_kind='station_service', root_class='StationMenu2App', screen_label='정거장 서비스',
            section_name=None, section_label=None, popup_label=None,
            control_name=None, control_class=hit_rw['control_class'], texts=hit_rw['texts'],
            description=None, focused_index=None, enabled=hit_rw['enabled'],
        )
        self.assertEqual(format_ui_focus(snap_rw), '정거장 서비스, Remote Workshop, No Pinned Blueprints, 사용할 수 없음')

        # 3. Available DSStationButton (_selectable=True, notificationLabel hidden) stays enabled without notice
        as3[0x30]['values']['_selectable'] = True
        as3[0x13]['own_visible'] = False
        nodes[0x13]['own_visible'] = False
        texts[0x12] = 'Advanced Maintenance\r'
        hit_avail = _walk_focus_tree(g, nodes[0x10], root_class='StationMenu2App')
        self.assertEqual(hit_avail['texts'], ('Advanced Maintenance',))
        self.assertIs(hit_avail['enabled'], True)

        # 4. Fallback via shipStatusContainer unnamed texts when StatusPanel refs & _selectable are absent
        as3[0x30]['values'] = {'_isFocused': True, '_enabled': True}
        as3[0x13]['own_visible'] = True
        nodes[0x13]['own_visible'] = True
        texts[0x12] = 'Livery\r'
        texts[0x14] = 'Unavailable'
        g_fb = _FakeGraph(nodes, as3, children, texts, refs_map={})
        hit_fb = _walk_focus_tree(g_fb, nodes[0x10], root_class='StationMenu2App')
        self.assertEqual(hit_fb['texts'], ('Livery',))
        self.assertIs(hit_fb['enabled'], False)

        # 5. NavigationStationButton (Shipyard) with _selectable=False deduplicates English 'Unavailable'
        nav_nodes = {
            0x40: {'address': 0x40, 'owner_slot': 1, 'name': None, 'kind': 'container', 'own_visible': True},
            0x41: {'address': 0x41, 'owner_slot': 2, 'name': 'labelField', 'kind': 'text', 'own_visible': True},
            0x42: {'address': 0x42, 'owner_slot': 3, 'name': 'infoField', 'kind': 'text', 'own_visible': True},
        }
        nav_as3 = {
            0x40: {'as3': 0x400, 'traits': 5, 'owner_slot': 1, 'display': 0x40,
                   'class': 'stationservices.components.ItemRenderers::NavigationStationButton',
                   'values': {'_isFocused': True, '_enabled': True, '_selectable': False}},
        }
        nav_g = _FakeGraph(nav_nodes, nav_as3, {0x40: [nav_nodes[0x41], nav_nodes[0x42]]},
                           {0x41: 'Shipyard', 0x42: 'Unavailable'})
        hit_nav = _walk_focus_tree(nav_g, nav_nodes[0x40], root_class='StationMenu2App')
        self.assertIsNotNone(hit_nav)
        self.assertEqual(hit_nav['texts'], ('Shipyard',))
        self.assertIs(hit_nav['enabled'], False)
        snap_nav = UIFocusSnapshot(
            screen_kind='station_service', root_class='StationMenu2App', screen_label='정거장 서비스',
            section_name=None, section_label=None, popup_label=None,
            control_name=None, control_class=hit_nav['control_class'], texts=hit_nav['texts'],
            description=None, focused_index=None, enabled=hit_nav['enabled'],
        )
        self.assertEqual(format_ui_focus(snap_nav), '정거장 서비스, Shipyard, 사용할 수 없음')

    def test_cargo_scoop_vector_formatting_and_target_panel_material_name(self):
        from native.hubs.scaleform.models import CompassSnapshot
        from native.hubs.scaleform.hud.telemetry import _read_target_panel_summary
        from native.hubs.scaleform.hud.compass_math import (
            cargo_scoop_exit_vector_from_twips,
            cargo_scoop_vector_from_twips,
            format_compass_direction,
        )

        # Dead center (2240, 1680) -> aligned + in capture zone
        vec0, az0, el0, off0, aligned0, zone0, _err0 = cargo_scoop_vector_from_twips(2240, 1680)
        self.assertEqual(vec0, (0.0, 1.0, 0.0))
        self.assertEqual((az0, el0, off0), (0.0, 0.0, 0.0))
        self.assertTrue(aligned0)
        self.assertTrue(zone0)

        # Live observed sample (2465, 1364): slightly right and above center, inside capture zone
        vec1, az1, el1, off1, aligned1, zone1, _err1 = cargo_scoop_vector_from_twips(2465, 1364)
        self.assertGreater(vec1[0], 0.0)
        self.assertGreater(vec1[2], 0.0)
        self.assertTrue(zone1)
        self.assertFalse(aligned1)
        self.assertAlmostEqual(az1, 2.81, delta=0.1)
        self.assertAlmostEqual(el1, 7.02, delta=0.1)

        # Outside central blue capture box (sx > 1.0)
        _v2, az2, el2, _off2, aligned2, zone2, _err2 = cargo_scoop_vector_from_twips(4000, 1680)
        self.assertFalse(zone2)
        self.assertFalse(aligned2)
        self.assertGreater(az2, 16.0)
        self.assertEqual(el2, 0.0)

        # Formatting: aligned, off-center with warning, out-of-cone
        snap_aligned = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, vector=vec0,
            azimuth_deg=0.0, elevation_deg=0.0, off_axis_deg=0.0, aligned=True, validated=True,
            source='cargo_scoop', scoop_in_range=True,
            target_name='Encrypted Data Storage', target_distance='120m',
        )
        self.assertEqual(
            format_compass_direction(snap_aligned),
            '화물 스쿠프, Encrypted Data Storage, 거리 120m, 중앙 정렬, 포획 구역',
        )
        snap_off = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, vector=vec1,
            azimuth_deg=12.0, elevation_deg=-8.0, off_axis_deg=14.4, aligned=False, validated=True,
            source='cargo_scoop', scoop_in_range=False, scoop_warning='TOO FAST',
            target_name='Food Cartridges', target_distance='1.21km',
        )
        self.assertEqual(
            format_compass_direction(snap_off),
            '화물 스쿠프, Food Cartridges, 거리 1.21km, 오른쪽 6도, 아래 4도, 포획 구역 밖, TOO FAST',
        )
        self.assertEqual(
            format_compass_direction(snap_off, concise=True),
            '오른쪽 6도, 아래 4도, TOO FAST',
        )
        snap_ooc = CompassSnapshot(
            active=True, in_front=False, prev_dir=3, validated=True,
            vector=(0.0, -1.0, 0.0), azimuth_deg=180.0, elevation_deg=0.0, off_axis_deg=180.0,
            source='cargo_scoop', scoop_in_range=False, scoop_out_of_cone=True,
            target_name='Encrypted Data Storage', target_distance='450m',
        )
        self.assertEqual(
            format_compass_direction(snap_ooc),
            '화물 스쿠프, Encrypted Data Storage, 거리 450m, 스쿠프 시야 밖, 천천히 선회하세요',
        )

        # Live exit-edge sample (4449, 302) -> rear-hemisphere pulsing vector pointing right & up
        evec, eaz, eel, eoff = cargo_scoop_exit_vector_from_twips(4449, 302)
        self.assertLess(evec[1], 0.0)
        self.assertGreater(evec[0], 0.0)
        self.assertGreater(evec[2], 0.0)
        self.assertAlmostEqual(eoff, 120.0, delta=0.5)
        snap_exit = CompassSnapshot(
            active=True, in_front=False, prev_dir=3, validated=True,
            vector=evec, azimuth_deg=eaz, elevation_deg=eel, off_axis_deg=eoff,
            source='cargo_scoop', scoop_in_range=False, scoop_out_of_cone=True,
            target_name='Encrypted Data Storage', target_distance='1.03km',
        )
        self.assertEqual(
            format_compass_direction(snap_exit),
            '화물 스쿠프, Encrypted Data Storage, 거리 1.03km, 스쿠프 시야 밖, 마지막 방향 오른쪽 위, 선회하세요',
        )
        snap_no_target = CompassSnapshot(
            active=False, in_front=False, prev_dir=0, validated=True,
            source='cargo_scoop', scoop_in_range=False, scoop_out_of_cone=False,
        )
        self.assertEqual(
            format_compass_direction(snap_no_target),
            '화물 스쿠프, 선택된 화물 없음',
        )

        # _read_target_panel_summary prefers visible infoContainerMaterial.itemHeaderText over stale info
        nodes = {
            0x01: {'address': 0x01, 'owner_slot': 1, 'name': 'content', 'kind': 'container', 'own_visible': True},
            0x10: {'address': 0x10, 'owner_slot': 2, 'name': 'targetPanel', 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 3, 'name': 'distance', 'kind': 'text', 'own_visible': True},
            0x12: {'address': 0x12, 'owner_slot': 4, 'name': 'shipName', 'kind': 'text', 'own_visible': True},
            0x13: {'address': 0x13, 'owner_slot': 5, 'name': 'info', 'kind': 'text', 'own_visible': True},
            0x14: {'address': 0x14, 'owner_slot': 6, 'name': 'infoContainerMaterial', 'kind': 'container', 'own_visible': True},
            0x15: {'address': 0x15, 'owner_slot': 7, 'name': 'itemHeaderText', 'kind': 'text', 'own_visible': True},
        }
        objs = {
            0x01: {'as3': 0x101, 'traits': 1, 'owner_slot': 1, 'display': 0x01, 'class': 'components::Content', 'own_visible': True, 'values': {}},
            0x10: {'as3': 0x110, 'traits': 2, 'owner_slot': 2, 'display': 0x10, 'class': 'components::TargetPanel', 'own_visible': True, 'values': {}},
            0x11: {'as3': 0x111, 'traits': 3, 'owner_slot': 3, 'display': 0x11, 'class': 'TextField', 'own_visible': True, 'text': '1.21km'},
            0x12: {'as3': 0x112, 'traits': 3, 'owner_slot': 4, 'display': 0x12, 'class': 'TextField', 'own_visible': True, 'text': 'Canister'},
            0x13: {'as3': 0x113, 'traits': 3, 'owner_slot': 5, 'display': 0x13, 'class': 'TextField', 'own_visible': True, 'text': 'Archias Port'},
            0x14: {'as3': 0x114, 'traits': 4, 'owner_slot': 6, 'display': 0x14, 'class': 'MovieClip', 'own_visible': True, 'values': {}},
            0x15: {'as3': 0x115, 'traits': 3, 'owner_slot': 7, 'display': 0x15, 'class': 'TextField', 'own_visible': True, 'text': 'Encrypted Data Storage'},
        }
        refs = {
            (0x101, 'targetPanel'): objs[0x10],
            (0x110, 'distance'): objs[0x11],
            (0x110, 'shipName'): objs[0x12],
            (0x110, 'info'): objs[0x13],
            (0x110, 'infoContainerMaterial'): objs[0x14],
        }
        g = _FakeGraph(nodes, objs, {0x14: [nodes[0x15]]}, {0x15: 'Encrypted Data Storage'}, refs_map=refs)
        tname, ttype, tdist = _read_target_panel_summary(g, objs[0x01], None)
        self.assertEqual((tname, ttype, tdist), ('Encrypted Data Storage', 'Canister', '1.21km'))

    def test_supercruise_eta_in_format_hud_telemetry_and_notification_queue_visibility_gate(self):
        from native.hubs.scaleform.models import HudTelemetrySnapshot
        from native.hubs.scaleform.hud.telemetry_format import format_hud_telemetry
        from native.hubs.scaleform.hud.ship_computer import _read_notification_queue_text

        sc_snap = HudTelemetrySnapshot(
            speed_text='2.00c',
            target_name='Coelho Station',
            target_distance='14.0Ls',
            cruise_distance='14.0Ls',
            validated=True,
        )
        dist_txt = format_hud_telemetry(sc_snap, 'distance', supercruise=True)
        self.assertIn('Coelho Station', dist_txt)
        self.assertIn('14.0 광초', dist_txt)
        self.assertIn('도달 약 7초', dist_txt)
        sum_txt = format_hud_telemetry(sc_snap, 'summary', supercruise=True)
        self.assertIn('도달 약 7초', sum_txt)

        # Hidden NotificationQueue MUST NOT leak Frontier design-time placeholder text!
        nodes = {
            0x01: {'address': 0x01, 'owner_slot': 1, 'name': 'content', 'kind': 'container', 'own_visible': True},
            0x10: {'address': 0x10, 'owner_slot': 2, 'name': 'middleNotification', 'kind': 'container', 'own_visible': False},
            0x11: {'address': 0x11, 'owner_slot': 3, 'name': 'standardNotification', 'kind': 'container', 'own_visible': True},
            0x12: {'address': 0x12, 'owner_slot': 4, 'name': 'label', 'kind': 'text', 'own_visible': True},
        }
        objs = {
            0x01: {'as3': 0x101, 'traits': 1, 'owner_slot': 1, 'display': 0x01, 'class': 'components::Content', 'own_visible': True, 'values': {}},
            0x10: {'as3': 0x110, 'traits': 2, 'owner_slot': 2, 'display': 0x10, 'class': 'components::NotificationQueue', 'own_visible': False, 'values': {'_showingMessage': False}},
            0x11: {'as3': 0x111, 'traits': 3, 'owner_slot': 3, 'display': 0x11, 'class': 'StandardNotification', 'own_visible': True, 'values': {}},
        }
        refs = {
            (0x101, 'middleNotification'): objs[0x10],
            (0x110, '_currentNotification'): objs[0x11],
        }
        g = _FakeGraph(nodes, objs, {0x11: [nodes[0x12]]}, {0x12: 'Repair Sequence Success: 2 Modules Repaired'}, refs_map=refs)
        self.assertIsNone(_read_notification_queue_text(g, objs[0x01], 'middleNotification', None))

        # When queue becomes visible and _showingMessage is missing (None), stay fail-closed.
        nodes[0x10]['own_visible'] = True
        objs[0x10]['own_visible'] = True
        objs[0x10]['values'].pop('_showingMessage', None)
        self.assertIsNone(_read_notification_queue_text(g, objs[0x01], 'middleNotification', None))

        # Only when queue is visible AND _showingMessage is explicitly True is text returned.
        objs[0x10]['values']['_showingMessage'] = True
        self.assertEqual(
            _read_notification_queue_text(g, objs[0x01], 'middleNotification', None),
            'Repair Sequence Success: 2 Modules Repaired',
        )

    def test_map_ui_app_buttons_search_rhs_summary_and_selection_fallback(self):
        from native.hubs.scaleform.dom import _collect_named_texts, _collect_structured_texts
        from native.hubs.scaleform.screens.map_ui import _read_map_selection_fallback

        # 1. LHSMenuButton + lhsButtonDetailsComponent ('Bookmarks') & timeField skip
        nodes = {
            0x01: {'address': 0x01, 'owner_slot': 1, 'name': None, 'kind': 'container', 'own_visible': True},
            0x02: {'address': 0x02, 'owner_slot': 2, 'name': 'leftHandPanel', 'kind': 'container', 'own_visible': True},
            0x03: {'address': 0x03, 'owner_slot': 3, 'name': None, 'kind': 'container', 'own_visible': True},
            0x04: {'address': 0x04, 'owner_slot': 4, 'name': 'lhsButtonDetailsComponent', 'kind': 'container', 'own_visible': True},
            0x05: {'address': 0x05, 'owner_slot': 5, 'name': 'label', 'kind': 'text', 'own_visible': True},
            0x06: {'address': 0x06, 'owner_slot': 6, 'name': 'timeField', 'kind': 'text', 'own_visible': True},
        }
        objs = {
            0x01: {'as3': 0x101, 'traits': 1, 'owner_slot': 1, 'display': 0x01, 'class': 'components::Content', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x02: {'as3': 0x102, 'traits': 2, 'owner_slot': 2, 'display': 0x02, 'class': 'components::LeftHandPanel', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x03: {'as3': 0x103, 'traits': 3, 'owner_slot': 3, 'display': 0x03, 'class': 'components.itemRenderers::LHSMenuButton', 'own_visible': True, 'values': {'_isFocused': True, '_enabled': True, '_toggled': False}},
            0x04: {'as3': 0x104, 'traits': 4, 'owner_slot': 4, 'display': 0x04, 'class': 'components::LHSButtonDetailsComponent', 'own_visible': True, 'values': {}},
        }
        refs = {(0x101, 'lhsButtonDetailsComponent'): objs[0x04]}
        g = _FakeGraph(
            nodes, objs,
            {0x01: [nodes[0x02], nodes[0x04], nodes[0x06]], 0x02: [nodes[0x03]], 0x04: [nodes[0x05]]},
            {0x05: 'Bookmarks', 0x06: '18:07:09'},
            refs_map=refs,
        )
        # timeField is skipped by both _collect_named_texts and _collect_structured_texts.
        self.assertEqual([t for _, t in _collect_named_texts(g, nodes[0x01])], ['Bookmarks'])
        self.assertEqual(_collect_structured_texts(g, nodes[0x01])[0], ('Bookmarks',))

        hit_lhs = _walk_focus_tree(g, nodes[0x01], root_class='MapUIApp')
        self.assertIsNotNone(hit_lhs)
        self.assertEqual(hit_lhs['section_label'], 'Left panel')
        self.assertEqual(hit_lhs['texts'], ('Bookmarks',))

        # 2. Toggled RHSMenuButton when rhsButtonDetailsComponent is hidden -> reads open drawer header
        nodes2 = {
            0x10: {'address': 0x10, 'owner_slot': 1, 'name': None, 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 2, 'name': 'rightHandPanel', 'kind': 'container', 'own_visible': True},
            0x12: {'address': 0x12, 'owner_slot': 3, 'name': None, 'kind': 'container', 'own_visible': True},
            0x13: {'address': 0x13, 'owner_slot': 4, 'name': 'rhsButtonDetailsComponent', 'kind': 'container', 'own_visible': False},
            0x14: {'address': 0x14, 'owner_slot': 5, 'name': None, 'kind': 'container', 'own_visible': True},
            0x15: {'address': 0x15, 'owner_slot': 6, 'name': 'rhsHeader', 'kind': 'container', 'own_visible': True},
            0x16: {'address': 0x16, 'owner_slot': 7, 'name': 'containerLabel', 'kind': 'container', 'own_visible': True},
            0x17: {'address': 0x17, 'owner_slot': 8, 'name': 'systemLabel', 'kind': 'container', 'own_visible': True},
            0x18: {'address': 0x18, 'owner_slot': 9, 'name': 'tf1', 'kind': 'text', 'own_visible': True},
            0x19: {'address': 0x19, 'owner_slot': 10, 'name': 'tf2', 'kind': 'text', 'own_visible': True},
            0x1A: {'address': 0x1A, 'owner_slot': 11, 'name': 'overlayRouteTracker', 'kind': 'container', 'own_visible': True},
            0x1B: {'address': 0x1B, 'owner_slot': 12, 'name': 'locationLbl', 'kind': 'text', 'own_visible': True},
            0x1C: {'address': 0x1C, 'owner_slot': 13, 'name': 'destination', 'kind': 'text', 'own_visible': True},
        }
        objs2 = {
            0x10: {'as3': 0x210, 'traits': 1, 'owner_slot': 1, 'display': 0x10, 'class': 'components::Content', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x11: {'as3': 0x211, 'traits': 2, 'owner_slot': 2, 'display': 0x11, 'class': 'components::RightHandPanel', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x12: {'as3': 0x212, 'traits': 3, 'owner_slot': 3, 'display': 0x12, 'class': 'components.itemRenderers::RHSMenuButton', 'own_visible': True, 'values': {'_isFocused': True, '_enabled': True, '_toggled': True}},
            0x13: {'as3': 0x213, 'traits': 4, 'owner_slot': 4, 'display': 0x13, 'class': 'components::RHSButtonDetailsComponent', 'own_visible': False, 'values': {}},
            0x14: {'as3': 0x214, 'traits': 5, 'owner_slot': 5, 'display': 0x14, 'class': 'components.rightHandPanels::GMSystemSummaryComponentRHS', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': False}},
            0x15: {'as3': 0x215, 'traits': 6, 'owner_slot': 6, 'display': 0x15, 'class': 'components::RHSHeaderDetails', 'own_visible': True, 'values': {}},
            0x16: {'as3': 0x216, 'traits': 7, 'owner_slot': 7, 'display': 0x16, 'class': 'core.components::Label', 'own_visible': True, 'values': {}},
            0x17: {'as3': 0x217, 'traits': 7, 'owner_slot': 8, 'display': 0x17, 'class': 'core.components::Label', 'own_visible': True, 'values': {}},
            0x1A: {'as3': 0x21A, 'traits': 8, 'owner_slot': 11, 'display': 0x1A, 'class': 'components::NewRouteTracker', 'own_visible': True, 'values': {}},
        }
        refs2 = {
            (0x210, 'rhsButtonDetailsComponent'): objs2[0x13],
            (0x210, 'rightHandPanel'): objs2[0x11],
            (0x210, 'overlayRouteTracker'): objs2[0x1A],
            (0x211, '_currentDisplayedPanel'): objs2[0x14],
            (0x214, 'rhsHeader'): objs2[0x15],
            (0x215, 'containerLabel'): objs2[0x16],
            (0x215, 'systemLabel'): objs2[0x17],
        }
        g2 = _FakeGraph(
            nodes2, objs2,
            {
                0x10: [nodes2[0x11], nodes2[0x13], nodes2[0x1A]],
                0x11: [nodes2[0x12], nodes2[0x14]],
                0x14: [nodes2[0x15]],
                0x15: [nodes2[0x16], nodes2[0x17]],
                0x16: [nodes2[0x18]],
                0x17: [nodes2[0x19]],
                0x1A: [nodes2[0x1B], nodes2[0x1C]],
            },
            {0x18: 'System Information', 0x19: 'Dromi', 0x1B: 'Matet', 0x1C: 'Dromi'},
            refs_map=refs2,
        )
        hit_rhs = _walk_focus_tree(g2, nodes2[0x10], root_class='MapUIApp')
        self.assertIsNotNone(hit_rhs)
        self.assertEqual(hit_rhs['texts'], ('System Information', 'Dromi'))
        self.assertIsNone(hit_rhs['toggled'])
        self.assertTrue(hit_rhs['expanded'])

        # 3. 3D/2D canvas selection fallback reads GMSystemSummaryComponentRHS + active route
        fb = _read_map_selection_fallback(g2, nodes2[0x10], None, is_system_map=False)
        self.assertIsNotNone(fb)
        self.assertEqual(fb[1], 'Right panel')
        self.assertIn('System Information', fb[2])
        self.assertIn('Dromi', fb[2])
        self.assertIn('경로 목적지 Dromi', fb[2])

        # 4. gmNameSearchComponent.nextButton reads 'Next search result' (NOT audio 'Next track')
        nodes3 = {
            0x30: {'address': 0x30, 'owner_slot': 1, 'name': 'gmNameSearchComponent', 'kind': 'container', 'own_visible': True},
            0x31: {'address': 0x31, 'owner_slot': 2, 'name': 'nextButton', 'kind': 'container', 'own_visible': True},
        }
        objs3 = {
            0x30: {'as3': 0x330, 'traits': 1, 'owner_slot': 1, 'display': 0x30, 'class': 'components::GMNameSearchComponent', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x31: {'as3': 0x331, 'traits': 2, 'owner_slot': 2, 'display': 0x31, 'class': 'core.components::Button', 'values': {'_isFocused': True, '_enabled': True}},
        }
        g3 = _FakeGraph(nodes3, objs3, {0x30: [nodes3[0x31]]}, {})
        for lang, next_exp in (('ko', '다음 검색 결과'), ('en', 'Next search result')):
            with self.subTest(lang=lang), use_language(lang):
                hit_next = _walk_focus_tree(g3, nodes3[0x30], root_class='MapUIApp')
                self.assertIsNotNone(hit_next)
                self.assertEqual(hit_next['section_label'], 'System search')
                self.assertEqual(hit_next['texts'], (next_exp,))

        # 5. Galaxy Map -> System Map transition re-announces screen_label even though root_class is MapUIApp
        gm = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='leftHandPanel', section_label='Left panel', popup_label=None,
            control_name=None, control_class='LHSMenuButton', texts=('Bookmarks',), gui_focus=6,
        )
        sm = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='System Map',
            section_name='rightHandPanel', section_label='Right panel', popup_label=None,
            control_name='map_selection', control_class='MapUIApp', texts=('Matet', 'Distance: 334Ls'), gui_focus=7,
        )
        self.assertIn('System Map', format_ui_focus(sm, prev_obs=gm))
        # Signature includes screen_label so MapUIApp mode transitions are never deduplicated.
        self.assertNotEqual(gm.signature, sm.signature)
        # Audio fallback keys do NOT leak onto MapUIApp controls.
        from native.hubs.scaleform.labels import _control_fallback_label
        self.assertIsNone(_control_fallback_label('previousButton', root_class='MapUIApp'))
        self.assertEqual(_control_fallback_label('previousButton', root_class='CockpitInternalPanelApp', section_name='audioPanel'), 'Previous track')

    def test_chat_window_inbox_entry_dialog_shim_and_role_panel_vertical_tab(self):
        # 1. ChatWindowApp InboxPanelShim -> InboxEntry (f=False, cf=None) -> InboxEntrySkin -> inboxEntryButton
        nodes = {
            0x01: {'address': 0x01, 'owner_slot': 1, 'name': 'inboxPanel', 'kind': 'container', 'own_visible': True},
            0x02: {'address': 0x02, 'owner_slot': 2, 'name': 'treeDataPane', 'kind': 'container', 'own_visible': True},
            0x03: {'address': 0x03, 'owner_slot': 3, 'name': None, 'kind': 'container', 'own_visible': True},
            0x04: {'address': 0x04, 'owner_slot': 4, 'name': None, 'kind': 'container', 'own_visible': True},
            0x05: {'address': 0x05, 'owner_slot': 5, 'name': 'container', 'kind': 'container', 'own_visible': True},
            0x06: {'address': 0x06, 'owner_slot': 6, 'name': 'inboxEntryButton', 'kind': 'container', 'own_visible': True},
            0x07: {'address': 0x07, 'owner_slot': 7, 'name': 'labelField', 'kind': 'text', 'own_visible': True},
            0x08: {'address': 0x08, 'owner_slot': 8, 'name': 'senderLabel', 'kind': 'text', 'own_visible': True},
            0x09: {'address': 0x09, 'owner_slot': 9, 'name': 'dateLabel', 'kind': 'text', 'own_visible': True},
        }
        objs = {
            0x01: {'as3': 0x101, 'traits': 1, 'owner_slot': 1, 'display': 0x01, 'class': 'InboxPanelShim', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x02: {'as3': 0x102, 'traits': 2, 'owner_slot': 2, 'display': 0x02, 'class': 'components::CommsTreeList', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x03: {'as3': 0x103, 'traits': 3, 'owner_slot': 3, 'display': 0x03, 'class': 'components.ItemRenderers::InboxEntry', 'values': {'_isFocused': False}},
            0x04: {'as3': 0x104, 'traits': 4, 'owner_slot': 4, 'display': 0x04, 'class': 'skins::InboxEntrySkin', 'values': {}},
            0x05: {'as3': 0x105, 'traits': 5, 'owner_slot': 5, 'display': 0x05, 'class': 'core.components::HBox', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x06: {'as3': 0x106, 'traits': 6, 'owner_slot': 6, 'display': 0x06, 'class': 'core.components::Button', 'values': {'_isFocused': True, '_enabled': True}},
        }
        g = _FakeGraph(
            nodes, objs,
            {
                0x01: [nodes[0x02]],
                0x02: [nodes[0x03]],
                0x03: [nodes[0x04]],
                0x04: [nodes[0x05]],
                0x05: [nodes[0x06]],
                0x06: [nodes[0x07], nodes[0x08], nodes[0x09]],
            },
            {0x07: 'Promotion to Peddler', 0x08: "Pilots' Federation", 0x09: '28 Nov 3312'},
        )
        hit_inbox = _walk_focus_tree(g, nodes[0x01], root_class='ChatWindowApp')
        self.assertIsNotNone(hit_inbox)
        self.assertEqual(hit_inbox['section_label'], 'Inbox')
        self.assertEqual(hit_inbox['texts'], ('Promotion to Peddler', "Pilots' Federation", '28 Nov 3312'))

        # 2. ChatWindowApp DialogPanelShim -> DialogPanelButton gets tooltip label + message body description
        nodes_dp = {
            0x20: {'address': 0x20, 'owner_slot': 1, 'name': 'dialogPanel', 'kind': 'container', 'own_visible': True},
            0x21: {'address': 0x21, 'owner_slot': 2, 'name': 'scaleContainer', 'kind': 'container', 'own_visible': True},
            0x22: {'address': 0x22, 'owner_slot': 3, 'name': 'itemPane', 'kind': 'container', 'own_visible': True},
            0x23: {'address': 0x23, 'owner_slot': 4, 'name': 'textField', 'kind': 'text', 'own_visible': True},
            0x24: {'address': 0x24, 'owner_slot': 5, 'name': 'footerField', 'kind': 'text', 'own_visible': True},
            0x25: {'address': 0x25, 'owner_slot': 6, 'name': None, 'kind': 'container', 'own_visible': True},
            0x26: {'address': 0x26, 'owner_slot': 7, 'name': 'tooltip', 'kind': 'container', 'own_visible': True},
            0x27: {'address': 0x27, 'owner_slot': 8, 'name': 'tf', 'kind': 'text', 'own_visible': True},
            0x28: {'address': 0x28, 'owner_slot': 9, 'name': 'buttonList', 'kind': 'container', 'own_visible': True},
            0x29: {'address': 0x29, 'owner_slot': 10, 'name': None, 'kind': 'container', 'own_visible': True},
        }
        objs_dp = {
            0x20: {'as3': 0x220, 'traits': 1, 'owner_slot': 1, 'display': 0x20, 'class': 'DialogPanelShim', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x21: {'as3': 0x221, 'traits': 2, 'owner_slot': 2, 'display': 0x21, 'class': 'core.components::VBox', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x22: {'as3': 0x222, 'traits': 3, 'owner_slot': 3, 'display': 0x22, 'class': 'elite.components.dialogPanel::DialogPanelItemPane', 'values': {'_isFocused': False, '_isChildFocused': False}},
            0x25: {'as3': 0x225, 'traits': 2, 'owner_slot': 6, 'display': 0x25, 'class': 'core.components::VBox', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x26: {'as3': 0x226, 'traits': 4, 'owner_slot': 7, 'display': 0x26, 'class': 'core.components::Label', 'values': {}},
            0x28: {'as3': 0x228, 'traits': 5, 'owner_slot': 9, 'display': 0x28, 'class': 'core.components::HMenu', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x29: {'as3': 0x229, 'traits': 6, 'owner_slot': 10, 'display': 0x29, 'class': 'elite.components.dialogPanel::DialogPanelButton', 'values': {'_isFocused': True, '_enabled': True}},
        }
        g_dp = _FakeGraph(
            nodes_dp, objs_dp,
            {
                0x20: [nodes_dp[0x21]],
                0x21: [nodes_dp[0x22], nodes_dp[0x24], nodes_dp[0x25]],
                0x22: [nodes_dp[0x23]],
                0x25: [nodes_dp[0x26], nodes_dp[0x28]],
                0x26: [nodes_dp[0x27]],
                0x28: [nodes_dp[0x29]],
            },
            {
                0x23: 'Congratulations, Commander. Advanced to Peddler.',
                0x24: 'This message will expire in 30 days',
                0x27: 'Back',
            },
        )
        hit_dp = _walk_focus_tree(g_dp, nodes_dp[0x20], root_class='ChatWindowApp')
        self.assertIsNotNone(hit_dp)
        self.assertEqual(hit_dp['popup_label'], 'Message Details')
        self.assertEqual(hit_dp['texts'], ('Back',))
        self.assertIn('Congratulations, Commander.', hit_dp['description'])
        self.assertIn('expire in 30 days', hit_dp['description'])

        # 3. RolePanel3App TabbedContentPanel -> VerticalTab with assets.RP_Icons::RP_Fighter
        nodes_rp = {
            0x40: {'address': 0x40, 'owner_slot': 1, 'name': 'tabbedContentPanel', 'kind': 'container', 'own_visible': True},
            0x41: {'address': 0x41, 'owner_slot': 2, 'name': 'tabBar', 'kind': 'container', 'own_visible': True},
            0x42: {'address': 0x42, 'owner_slot': 3, 'name': None, 'kind': 'container', 'own_visible': True},
            0x43: {'address': 0x43, 'owner_slot': 4, 'name': None, 'kind': 'container', 'own_visible': True},
        }
        objs_rp = {
            0x40: {'as3': 0x440, 'traits': 1, 'owner_slot': 1, 'display': 0x40, 'class': 'components::TabbedContentPanel', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x41: {'as3': 0x441, 'traits': 2, 'owner_slot': 2, 'display': 0x41, 'class': 'core.components::VBox', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x42: {'as3': 0x442, 'traits': 3, 'owner_slot': 3, 'display': 0x42, 'class': 'components::VerticalTab', 'values': {'_isFocused': True, '_enabled': True}},
            0x43: {'as3': 0x443, 'traits': 4, 'owner_slot': 4, 'display': 0x43, 'class': 'assets.RP_Icons::RP_Fighter', 'values': {}},
        }
        g_rp = _FakeGraph(nodes_rp, objs_rp, {0x40: [nodes_rp[0x41]], 0x41: [nodes_rp[0x42]], 0x42: [nodes_rp[0x43]]}, {})
        hit_rp = _walk_focus_tree(g_rp, nodes_rp[0x40], root_class='RolePanel3App')
        self.assertIsNotNone(hit_rp)
        self.assertEqual(hit_rp['section_label'], 'Role')
        self.assertEqual(hit_rp['texts'], ('Fighter',))

    def test_live_flight_ui_regressions_badge_buttons_deep_dialog_tooltip_long_inbox_title_and_comma_speed(self):
        from native.hubs.scaleform.hud.telemetry_format import format_speed_value

        # 1. Comma-formatted glide speed ('2,342') gets m/s unit
        self.assertEqual(format_speed_value('2,342'), '2,342 m/s')
        self.assertEqual(format_speed_value('2,342', throttle_desired=-0.5), '후진 2,342 m/s')

        # 2. Long inbox subject in labelField (>= 48 chars, no sentence period) stays ahead of dateLabel
        primary, desc = _order_and_clean_texts([
            ('dateLabel', '28 Nov 3312'),
            ('labelField', "Pilots' Federation Administration Reputation change"),
        ])
        self.assertEqual(primary, ("Pilots' Federation Administration Reputation change", '28 Nov 3312'))
        self.assertIsNone(desc)

        # 3. MapUIApp LHSMenuButton with numeric counter badge '0' STILL resolves tooltip label and keeps count
        nodes = {
            0x01: {'address': 0x01, 'owner_slot': 1, 'name': None, 'kind': 'container', 'own_visible': True},
            0x02: {'address': 0x02, 'owner_slot': 2, 'name': 'leftHandPanel', 'kind': 'container', 'own_visible': True},
            0x03: {'address': 0x03, 'owner_slot': 3, 'name': None, 'kind': 'container', 'own_visible': True},
            0x04: {'address': 0x04, 'owner_slot': 4, 'name': 'badge', 'kind': 'text', 'own_visible': True},
            0x05: {'address': 0x05, 'owner_slot': 5, 'name': 'lhsButtonDetailsComponent', 'kind': 'container', 'own_visible': True},
            0x06: {'address': 0x06, 'owner_slot': 6, 'name': 'label', 'kind': 'text', 'own_visible': True},
        }
        objs = {
            0x01: {'as3': 0x101, 'traits': 1, 'owner_slot': 1, 'display': 0x01, 'class': 'components::Content', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x02: {'as3': 0x102, 'traits': 2, 'owner_slot': 2, 'display': 0x02, 'class': 'components::LeftHandPanel', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x03: {'as3': 0x103, 'traits': 3, 'owner_slot': 3, 'display': 0x03, 'class': 'components.itemRenderers::LHSMenuButton', 'own_visible': True, 'values': {'_isFocused': True, '_enabled': True, '_toggled': False}},
            0x05: {'as3': 0x105, 'traits': 4, 'owner_slot': 5, 'display': 0x05, 'class': 'components::LHSButtonDetailsComponent', 'own_visible': True, 'values': {}},
        }
        g = _FakeGraph(
            nodes, objs,
            {0x01: [nodes[0x02], nodes[0x05]], 0x02: [nodes[0x03]], 0x03: [nodes[0x04]], 0x05: [nodes[0x06]]},
            {0x04: '0', 0x06: 'Missions'},
            refs_map={(0x101, 'lhsButtonDetailsComponent'): objs[0x05]},
        )
        hit_badge = _walk_focus_tree(g, nodes[0x01], root_class='MapUIApp')
        self.assertIsNotNone(hit_badge)
        self.assertEqual(hit_badge['texts'], ('Missions', '0'))

        # 4. Empty MapUIApp searchField reads '검색창 비어 있음' instead of '항목 없음'
        nodes_sf = {
            0x10: {'address': 0x10, 'owner_slot': 1, 'name': 'gmNameSearchComponent', 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 2, 'name': 'searchField', 'kind': 'container', 'own_visible': True},
        }
        objs_sf = {
            0x10: {'as3': 0x210, 'traits': 1, 'owner_slot': 1, 'display': 0x10, 'class': 'components::GMNameSearchComponent', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x11: {'as3': 0x211, 'traits': 2, 'owner_slot': 2, 'display': 0x11, 'class': 'core.components::InputField', 'values': {'_isFocused': True, '_enabled': True}},
        }
        g_sf = _FakeGraph(nodes_sf, objs_sf, {0x10: [nodes_sf[0x11]]}, {})
        hit_sf = _walk_focus_tree(g_sf, nodes_sf[0x10], root_class='MapUIApp')
        self.assertEqual(hit_sf['texts'], ('검색창 비어 있음',))

        # 5. Deeply nested DialogPanelButton (>5 ancestors below VBox) still resolves tooltip 'Back' and orders body before footer
        nodes_dp = {
            0x20: {'address': 0x20, 'owner_slot': 1, 'name': 'dialogPanel', 'kind': 'container', 'own_visible': True},
            0x21: {'address': 0x21, 'owner_slot': 2, 'name': 'scaleContainer', 'kind': 'container', 'own_visible': True},
            0x22: {'address': 0x22, 'owner_slot': 3, 'name': 'footerField', 'kind': 'container', 'own_visible': True},
            0x23: {'address': 0x23, 'owner_slot': 4, 'name': 'ftf', 'kind': 'text', 'own_visible': True},
            0x24: {'address': 0x24, 'owner_slot': 5, 'name': 'content', 'kind': 'container', 'own_visible': True},
            0x25: {'address': 0x25, 'owner_slot': 6, 'name': 'itemPane', 'kind': 'container', 'own_visible': True},
            0x26: {'address': 0x26, 'owner_slot': 7, 'name': 'textField', 'kind': 'text', 'own_visible': True},
            0x27: {'address': 0x27, 'owner_slot': 8, 'name': None, 'kind': 'container', 'own_visible': True},
            0x28: {'address': 0x28, 'owner_slot': 9, 'name': None, 'kind': 'container', 'own_visible': True},
            0x29: {'address': 0x29, 'owner_slot': 10, 'name': 'tooltip', 'kind': 'container', 'own_visible': True},
            0x2A: {'address': 0x2A, 'owner_slot': 11, 'name': 'ttf', 'kind': 'text', 'own_visible': True},
            0x2B: {'address': 0x2B, 'owner_slot': 12, 'name': 'buttonBarContainer', 'kind': 'container', 'own_visible': True},
            0x2C: {'address': 0x2C, 'owner_slot': 13, 'name': None, 'kind': 'container', 'own_visible': True},
            0x2D: {'address': 0x2D, 'owner_slot': 14, 'name': 'buttonList', 'kind': 'container', 'own_visible': True},
            0x2E: {'address': 0x2E, 'owner_slot': 15, 'name': None, 'kind': 'container', 'own_visible': True},
            0x2F: {'address': 0x2F, 'owner_slot': 16, 'name': None, 'kind': 'container', 'own_visible': True},
        }
        objs_dp = {
            0x20: {'as3': 0x320, 'traits': 1, 'owner_slot': 1, 'display': 0x20, 'class': 'DialogPanelShim', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x21: {'as3': 0x321, 'traits': 2, 'owner_slot': 2, 'display': 0x21, 'class': 'core.components::VBox', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x22: {'as3': 0x322, 'traits': 3, 'owner_slot': 3, 'display': 0x22, 'class': 'core.components::TextArea', 'values': {}},
            0x24: {'as3': 0x324, 'traits': 4, 'owner_slot': 5, 'display': 0x24, 'class': 'core.components::HBox', 'values': {'_isFocused': False, '_isChildFocused': False}},
            0x25: {'as3': 0x325, 'traits': 5, 'owner_slot': 6, 'display': 0x25, 'class': 'elite.components.dialogPanel::DialogPanelItemPane', 'values': {}},
            0x27: {'as3': 0x327, 'traits': 2, 'owner_slot': 8, 'display': 0x27, 'class': 'core.components::VBox', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x29: {'as3': 0x329, 'traits': 6, 'owner_slot': 10, 'display': 0x29, 'class': 'core.components::Label', 'values': {}},
            0x2B: {'as3': 0x32B, 'traits': 4, 'owner_slot': 12, 'display': 0x2B, 'class': 'core.components::HBox', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x2D: {'as3': 0x32D, 'traits': 7, 'owner_slot': 14, 'display': 0x2D, 'class': 'core.components::HMenu', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x2F: {'as3': 0x32F, 'traits': 8, 'owner_slot': 16, 'display': 0x2F, 'class': 'elite.components.dialogPanel::DialogPanelButton', 'values': {'_isFocused': True, '_enabled': True}},
        }
        g_dp = _FakeGraph(
            nodes_dp, objs_dp,
            {
                0x20: [nodes_dp[0x21]],
                0x21: [nodes_dp[0x22], nodes_dp[0x24], nodes_dp[0x27]],
                0x22: [nodes_dp[0x23]],
                0x24: [nodes_dp[0x25]],
                0x25: [nodes_dp[0x26]],
                0x27: [nodes_dp[0x28]],
                0x28: [nodes_dp[0x29], nodes_dp[0x2B]],
                0x29: [nodes_dp[0x2A]],
                0x2B: [nodes_dp[0x2C]],
                0x2C: [nodes_dp[0x2D]],
                0x2D: [nodes_dp[0x2E]],
                0x2E: [nodes_dp[0x2F]],
            },
            {0x23: 'This message will expire in 30 days', 0x26: 'Congratulations, Commander.', 0x2A: 'Back'},
        )
        hit_dp = _walk_focus_tree(g_dp, nodes_dp[0x20], root_class='ChatWindowApp')
        self.assertEqual(hit_dp['texts'], ('Back',))
        self.assertTrue(hit_dp['description'].startswith('Congratulations, Commander.'))
        self.assertTrue(hit_dp['description'].endswith('expire in 30 days'))

    def test_orbital_hud_formatting_angle_normalization_and_gravity_parsing(self):
        from native.hubs.scaleform.models import OrbitalHudSnapshot
        from native.hubs.scaleform.hud.orbital import (
            format_orbital_hud,
            normalize_angle_180,
            parse_gravity_g,
        )

        self.assertEqual(normalize_angle_180(0.0), 0.0)
        self.assertEqual(normalize_angle_180(-180.0), 180.0)
        self.assertEqual(normalize_angle_180(180.0), 180.0)
        self.assertAlmostEqual(normalize_angle_180(190.0), -170.0)
        self.assertAlmostEqual(normalize_angle_180(-176.68), -176.68)

        self.assertEqual(parse_gravity_g(' 3.9606°\r-73.3495°\r 0.41G'), 0.41)
        self.assertEqual(parse_gravity_g('1.85G'), 1.85)
        self.assertIsNone(parse_gravity_g('no gravity here'))

        # Inverted surface flight snapshot (matching Dromi 3 a live capture)
        snap_inv = OrbitalHudSnapshot(
            active=True, pitch_deg=-10.66, roll_deg=-176.68, heading_deg=39.65,
            altitude_text='165m', gravity_g=0.41, validated=True,
        )
        txt_inv = format_orbital_hud(snap_inv, body_name='Dromi 3 a', mass_locked=True)
        self.assertIn('Dromi 3 a', txt_inv)
        self.assertIn('중력 0.41G', txt_inv)
        self.assertIn('고도 165m', txt_inv)
        self.assertIn('기수 수평 아래 11도', txt_inv)
        self.assertIn('기체 뒤집힘 오른쪽으로 롤 177도', txt_inv)
        self.assertIn('방위 40도', txt_inv)
        self.assertIn('질량 잠금', txt_inv)

        # Level + high gravity + landing guide aligned
        snap_lvl = OrbitalHudSnapshot(
            active=True, pitch_deg=1.0, roll_deg=-1.5, heading_deg=0.2,
            altitude_text='24m', gravity_g=1.85,
            landing_guide_shown=True, landing_guide_state=1,
            suitable_terrain=True, landing_locked=True, validated=True,
        )
        txt_lvl = format_orbital_hud(snap_lvl, body_name='Achenar 3')
        self.assertIn('중력 1.85G 고중력 주의', txt_lvl)
        self.assertIn('완전 수평', txt_lvl)
        self.assertIn('방위 0도 북쪽', txt_lvl)
        self.assertIn('착륙 가능 지형 수평 정렬 완료', txt_lvl)

        # Inactive HUD without Status.json altitude
        self.assertIn('활성화되어 있지 않습니다', format_orbital_hud(OrbitalHudSnapshot(active=False)))

        # Status.json telemetry fallback when Scaleform snapshot is None during Orbital Cruise / Glide (KO & EN)
        from elite_access.i18n import use_language
        with use_language('ko'):
            fb_oc_ko = format_orbital_hud(
                None, body_name='Dromi 3 a', altitude_m=1_460_000.0, heading_deg=195.0, supercruise=True,
            )
            self.assertIn('Dromi 3 a', fb_oc_ko)
            self.assertIn('궤도 크루즈', fb_oc_ko)
            self.assertIn('고도 1.46Mm', fb_oc_ko)
            self.assertIn('방위 195도', fb_oc_ko)
            self.assertIn('자세 HUD 일시 미수신', fb_oc_ko)
            self.assertNotIn('피치', fb_oc_ko)

            fb_gl_ko = format_orbital_hud(
                None, body_name='Dromi 3 a', altitude_m=3_340.0, heading_deg=61.0, glide_mode=True,
            )
            self.assertIn('글라이드 중', fb_gl_ko)
            self.assertIn('고도 3.3km', fb_gl_ko)

        with use_language('en'):
            fb_oc_en = format_orbital_hud(
                None, body_name='Dromi 3 a', altitude_m=1_460_000.0, heading_deg=195.0, supercruise=True,
            )
            self.assertIn('Dromi 3 a', fb_oc_en)
            self.assertIn('Orbital cruise', fb_oc_en)
            self.assertIn('Altitude 1.46Mm', fb_oc_en)
            self.assertIn('Heading 195 degrees', fb_oc_en)
            self.assertIn('Attitude HUD temporarily unavailable', fb_oc_en)
            self.assertNotIn('Pitch', fb_oc_en)

            fb_inact_en = format_orbital_hud(
                OrbitalHudSnapshot(active=False), body_name='Dromi 3 a', altitude_m=31_200.0, supercruise=True,
            )
            self.assertIn('Altitude 31.2km', fb_inact_en)
            self.assertIn('Orbital HUD inactive', fb_inact_en)

    def test_parse_percent_value_and_heat_hull_warning_threshold_suppression(self):
        from native.hubs.scaleform.hud.telemetry import _parse_percent_value, read_hud_telemetry
        from unittest.mock import Mock, patch

        self.assertEqual(_parse_percent_value('39%'), 39.0)
        self.assertEqual(_parse_percent_value('102.5%'), 102.5)
        self.assertIsNone(_parse_percent_value(''))

        # Synthetic read_hud_telemetry check: cached heatWarningLabel text at 39% must NOT set heat_warning=True,
        # while 85% MUST preserve heat_warning=True; hullWarningLabel at 95% suppressed, at 20% preserved.
        class _FakeSession:
            game = {'pid': 1234, 'creation': 133000000000000000, 'path': r'C:\Games\EliteDangerous64.exe'}
            build_id = __import__('native.hubs.scaleform.constants', fromlist=['BUILD_ID']).BUILD_ID
            module_base = 0x1000
            def begin(self, *a, **k): pass

        def _run_case(heat_str, hull_str):
            refs = {
                (1, '_content'): {'as3': 2, 'own_visible': True},
                (2, 'heat'): {'as3': 3, 'own_visible': True},
                (2, 'heatWarningLabel'): {'as3': 4, 'own_visible': True},
                (2, 'hullWarningLabel'): {'as3': 5, 'own_visible': True},
                (2, 'playerHullIndicator'): {'as3': 6, 'own_visible': True},
            }
            texts = {
                (3, 'label'): heat_str,
                (4, 'label'): 'OVERHEAT',
                (5, 'label'): 'HULL CRITICAL',
                (6, '_valueField'): hull_str,
            }
            fake_graph = Mock()
            fake_graph.nodes = {}
            fake_graph.from_display.return_value = {'as3': 1}
            with patch('native.hubs.scaleform.hud.telemetry.read_ui_scheduler_components', return_value={'components': [0]}), \
                 patch('native.hubs.scaleform.hud.telemetry._read_registered_resources_fast', return_value={'settled': True, 'manager': '0x10', 'resources': [{'resource': '0x100', 'node': '0x200'}]}), \
                 patch('native.hubs.scaleform.hud.telemetry._read_resource_chain_fast', return_value={'root': '0x300', 'root_owner_slot': '0x301'}), \
                 patch('native.hubs.scaleform.hud.telemetry.DiscoveryPacket', return_value=fake_graph), \
                 patch('native.hubs.scaleform.hud.telemetry._cached_class_name', return_value='CockpitGaugePanelApp'), \
                 patch('native.hubs.scaleform.memory._read_reference_fast', side_effect=lambda _g, obj, fld, _c, **_kw: refs.get((obj['as3'], fld))), \
                 patch('native.hubs.scaleform.hud.telemetry._read_reference_fast', side_effect=lambda _g, obj, fld, _c, **_kw: refs.get((obj['as3'], fld))), \
                 patch('native.hubs.scaleform.hud.telemetry._read_text_ref', side_effect=lambda _g, obj, fld, _c: texts.get((obj['as3'], fld))), \
                 patch('native.hubs.scaleform.hud.telemetry._finish_packet', return_value={'validated': True, 'identity_and_file_verified_at_end': True}):
                return read_hud_telemetry(_FakeSession(), game=_FakeSession.game, topic='vitals')

        cool = _run_case('39%', '95%')
        self.assertFalse(cool.heat_warning)
        self.assertFalse(cool.hull_warning)

        hot = _run_case('85%', '20%')
        self.assertTrue(hot.heat_warning)
        self.assertTrue(hot.hull_warning)

        unknown_num = _run_case(None, None)
        self.assertTrue(unknown_num.heat_warning)
        self.assertTrue(unknown_num.hull_warning)

    def test_hud_telemetry_docking_topic_and_companion_fields(self):
        from native.hubs.scaleform.models import HudTelemetrySnapshot
        from native.hubs.scaleform.hud.telemetry import read_hud_telemetry
        from unittest.mock import Mock, patch

        default_snap = HudTelemetrySnapshot()
        self.assertIsNone(default_snap.docking_info_text)
        self.assertIsNone(default_snap.docking_speed_text)
        self.assertIsNone(default_snap.docking_speed_correct)
        self.assertIsNone(default_snap.docking_speed_too_fast)
        rec = default_snap.to_record()
        for k in ('docking_info_text', 'docking_speed_text', 'docking_speed_correct', 'docking_speed_too_fast'):
            self.assertIn(k, rec)

        class _FakeSession:
            game = {'pid': 1234, 'creation': 133000000000000000, 'path': r'C:\Games\EliteDangerous64.exe'}
            build_id = __import__('native.hubs.scaleform.constants', fromlist=['BUILD_ID']).BUILD_ID
            module_base = 0x1000
            def begin(self, *a, **k): pass

        def _run_dock(topic, *, di_vis=True, tf=None, tf_short='PAD 16', ds_vis=True,
                      ds_text='&18', corr=None, fast=None, ds_ratio=None, speed_text='18'):
            refs = {
                (1, '_content'): {'as3': 2, 'own_visible': True},
                (2, 'dockingInfo'): {'as3': 3, 'own_visible': di_vis},
                (2, 'dockingSpeed'): {'as3': 4, 'own_visible': ds_vis},
            }
            texts = {
                (2, 'speedText'): speed_text,
                (3, 'tf'): tf,
                (3, 'tfShort'): tf_short,
                (4, 'speedText'): ds_text,
            }
            bools = {(4, '_correctSpeed'): corr, (4, '_tooFastSpeed'): fast}
            nums = {(4, '_speed'): ds_ratio}
            touched_fields: list[str] = []

            def _fake_ref(_g, obj, fld, _c, **_kw):
                touched_fields.append(fld)
                return refs.get((obj['as3'], fld))

            fake_graph = Mock()
            fake_graph.nodes = {}
            fake_graph.from_display.return_value = {'as3': 1}
            with patch('native.hubs.scaleform.hud.telemetry.read_ui_scheduler_components', return_value={'components': [0]}), \
                 patch('native.hubs.scaleform.hud.telemetry._read_registered_resources_fast', return_value={'settled': True, 'manager': '0x10', 'resources': [{'resource': '0x100', 'node': '0x200'}]}), \
                 patch('native.hubs.scaleform.hud.telemetry._read_resource_chain_fast', return_value={'root': '0x300', 'root_owner_slot': '0x301'}), \
                 patch('native.hubs.scaleform.hud.telemetry.DiscoveryPacket', return_value=fake_graph), \
                 patch('native.hubs.scaleform.hud.telemetry._cached_class_name', return_value='CockpitGaugePanelApp'), \
                 patch('native.hubs.scaleform.memory._read_reference_fast', side_effect=_fake_ref), \
                 patch('native.hubs.scaleform.hud.telemetry._read_reference_fast', side_effect=_fake_ref), \
                 patch('native.hubs.scaleform.hud.telemetry._read_text_ref', side_effect=lambda _g, obj, fld, _c: texts.get((obj['as3'], fld))), \
                 patch('native.hubs.scaleform.hud.telemetry._read_field_fast', side_effect=lambda _g, obj, fld, _k, _c: bools.get((obj['as3'], fld))), \
                 patch('native.hubs.scaleform.hud.telemetry._read_number_field', side_effect=lambda _g, obj, fld, _c: nums.get((obj['as3'], fld))), \
                 patch('native.hubs.scaleform.hud.telemetry._finish_packet', return_value={'validated': True, 'identity_and_file_verified_at_end': True}):
                snap = read_hud_telemetry(_FakeSession(), game=_FakeSession.game, topic=topic)
            return snap, touched_fields

        # 1. Fast topic='docking' reads ONLY dockingInfo, dockingSpeed, speedText (not heat/shields/target/cruise).
        snap_fast, touched = _run_dock('docking', tf=None, tf_short='PAD 16', ds_text='&18', corr=True, fast=False)
        self.assertEqual(snap_fast.docking_info_text, 'PAD 16')
        self.assertEqual(snap_fast.docking_speed_text, '18')
        self.assertTrue(snap_fast.docking_speed_correct)
        self.assertFalse(snap_fast.docking_speed_too_fast)
        self.assertEqual(snap_fast.speed_text, '18')
        for forbidden in ('heat', 'shields', 'playerHullIndicator', 'targetPanel', 'cruisePanel', 'locationPanel'):
            self.assertNotIn(forbidden, touched)

        # 2. Real-game DockingSpeed._speed ratio fallback (> 1.0 => too fast, <= 1.0 => correct).
        snap_too_fast, _ = _run_dock('docking', tf='APPROACH LANDING PAD 04', ds_text='&45', ds_ratio=1.35)
        self.assertEqual(snap_too_fast.docking_info_text, 'APPROACH LANDING PAD 04')
        self.assertEqual(snap_too_fast.docking_speed_text, '45')
        self.assertFalse(snap_too_fast.docking_speed_correct)
        self.assertTrue(snap_too_fast.docking_speed_too_fast)

        snap_ok_ratio, _ = _run_dock('summary', tf='ALIGN WITH PAD', ds_text='&8', ds_ratio=0.6)
        self.assertEqual(snap_ok_ratio.docking_info_text, 'ALIGN WITH PAD')
        self.assertTrue(snap_ok_ratio.docking_speed_correct)
        self.assertFalse(snap_ok_ratio.docking_speed_too_fast)

        # 3. Hidden dockingInfo / dockingSpeed stays None (fail-closed on own_visible is True).
        snap_hidden, _ = _run_dock('docking', di_vis=False, ds_vis=False, ds_ratio=1.5)
        self.assertIsNone(snap_hidden.docking_info_text)
        self.assertIsNone(snap_hidden.docking_speed_text)
        self.assertIsNone(snap_hidden.docking_speed_correct)
        self.assertIsNone(snap_hidden.docking_speed_too_fast)

    def test_orbital_hud_rate_of_descent_gauge_fields(self):
        from native.hubs.scaleform.models import OrbitalHudSnapshot
        from native.hubs.scaleform.hud.orbital import read_orbital_hud
        from unittest.mock import Mock, patch

        default_orb = OrbitalHudSnapshot(active=False)
        self.assertFalse(default_orb.rate_of_descent_shown)
        self.assertFalse(default_orb.rate_of_descent_danger)
        rec = default_orb.to_record()
        self.assertFalse(rec['rate_of_descent_shown'])
        self.assertFalse(rec['rate_of_descent_danger'])

        class _FakeSession:
            game = {'pid': 1234, 'creation': 133000000000000000, 'path': r'C:\Games\EliteDangerous64.exe'}
            build_id = __import__('native.hubs.scaleform.constants', fromlist=['BUILD_ID']).BUILD_ID
            module_base = 0x1000
            def begin(self, *a, **k): pass

        def _run_orb(*, fast_attitude=False, rod_shown=True, pip_cls='OrbitalHud_fla::RateOfDescentGaugePipLightDownRed_32', pip_vis=True):
            pip_cont_node = {'address': 0x500, 'owner_slot': 0x500, 'kind': 'container', 'name': 'pipContainer', 'own_visible': True}
            pip_wrap_node = {'address': 0x501, 'owner_slot': 0x501, 'kind': 'container', 'name': 'pip0', 'own_visible': True}
            pip_light_node = {'address': 0x502, 'owner_slot': 0x502, 'kind': 'container', 'name': 'light', 'own_visible': pip_vis}

            children_map = {
                0x500: [pip_wrap_node],
                0x501: [pip_light_node],
                0x502: [],
            }
            cls_map = {
                1: 'OrbitalHudApp',
                0x501: 'RateOfDescentGaugePip',
                0x502: pip_cls,
            }
            refs = {
                (1, 'rateOfDescentGauge'): {'as3': 10, 'own_visible': True},
                (10, 'pipContainer'): {'as3': 11, 'own_visible': True, 'display': 0x500},
            }
            fields = {
                (1, 'isOpen'): True,
                (10, '_shown'): rod_shown,
            }
            fake_graph = Mock()
            fake_graph.nodes = {0x300: {'own_visible': True}, 0x500: pip_cont_node}
            fake_graph.menu = Mock()
            fake_graph.menu.children.side_effect = lambda node: children_map.get(node['address'], ())
            fake_graph.from_display.side_effect = lambda addr, _slot: {'as3': 1 if addr == 0x300 else addr}

            with patch('native.hubs.scaleform.hud.orbital.read_ui_scheduler_components', return_value={'components': [0]}), \
                 patch('native.hubs.scaleform.hud.orbital._read_registered_resources_fast', return_value={'settled': True, 'manager': '0x10', 'resources': [{'resource': '0x100', 'node': '0x200'}]}), \
                 patch('native.hubs.scaleform.hud.orbital._read_resource_chain_fast', return_value={'root': '0x300', 'root_owner_slot': '0x301'}), \
                 patch('native.hubs.scaleform.hud.orbital.DiscoveryPacket', return_value=fake_graph), \
                 patch('native.hubs.scaleform.memory._cached_class_name', side_effect=lambda _g, obj, _c: cls_map.get(obj['as3'], '')), \
                 patch('native.hubs.scaleform.hud.orbital._cached_class_name', side_effect=lambda _g, obj, _c: cls_map.get(obj['as3'], '')), \
                 patch('native.hubs.scaleform.hud.orbital._read_reference_fast', side_effect=lambda _g, obj, fld, _c: refs.get((obj['as3'], fld))), \
                 patch('native.hubs.scaleform.hud.orbital._read_field_fast', side_effect=lambda _g, obj, fld, _k, _c: fields.get((obj['as3'], fld))), \
                 patch('native.hubs.scaleform.hud.orbital._finish_packet', return_value={'validated': True, 'identity_and_file_verified_at_end': True}):
                return read_orbital_hud(_FakeSession(), game=_FakeSession.game, fast_attitude=fast_attitude)

        # 1. Visible red grandchild pip => danger True
        danger_snap = _run_orb(rod_shown=True, pip_cls='OrbitalHud_fla::RateOfDescentGaugePipLightDownRed_32', pip_vis=True)
        self.assertTrue(danger_snap.active)
        self.assertTrue(danger_snap.rate_of_descent_shown)
        self.assertTrue(danger_snap.rate_of_descent_danger)

        # 2. Normal (non-red) pip or hidden red pip => danger False
        normal_snap = _run_orb(rod_shown=True, pip_cls='OrbitalHud_fla::RateOfDescentGaugePipLightDown_30', pip_vis=True)
        self.assertTrue(normal_snap.rate_of_descent_shown)
        self.assertFalse(normal_snap.rate_of_descent_danger)

        hidden_red_snap = _run_orb(rod_shown=True, pip_cls='OrbitalHud_fla::RateOfDescentGaugePipLightUpRed_34', pip_vis=False)
        self.assertTrue(hidden_red_snap.rate_of_descent_shown)
        self.assertFalse(hidden_red_snap.rate_of_descent_danger)

        # 3. _shown=False or fast_attitude=True => both False
        unshown_snap = _run_orb(rod_shown=False)
        self.assertFalse(unshown_snap.rate_of_descent_shown)
        self.assertFalse(unshown_snap.rate_of_descent_danger)

        fast_snap = _run_orb(fast_attitude=True, rod_shown=True)
        self.assertFalse(fast_snap.rate_of_descent_shown)
        self.assertFalse(fast_snap.rate_of_descent_danger)

        # 4. Synthetic visible UpRed (ascent) pip must NOT report descent danger
        ascent_red_snap = _run_orb(rod_shown=True, pip_cls='OrbitalHud_fla::RateOfDescentGaugePipLightUpRed_34', pip_vis=True)
        self.assertTrue(ascent_red_snap.rate_of_descent_shown)
        self.assertFalse(ascent_red_snap.rate_of_descent_danger)

    def test_orbital_hud_rate_of_descent_movieclip_frame_4_gating(self):
        """Verified RateOfDescentGauge MovieClip frame semantics: frame 2 (unlit red zone) is safe; only descent frame 4 is danger."""
        import struct
        from native.hubs.scaleform.hud.orbital import (
            _ORBITAL_MOVIECLIP_DISPLAY_VTABLE_RVA,
            _has_visible_red_descent_pip,
        )
        from unittest.mock import Mock

        module_base = 0x140000000
        vt_bytes = struct.pack('<Q', module_base + _ORBITAL_MOVIECLIP_DISPLAY_VTABLE_RVA)
        pip_cont_node = {'address': 0x5000, 'owner_slot': 0x5000, 'kind': 'container', 'name': 'pipContainer', 'own_visible': True}

        def _eval_stack(frames_one_based: list[int]) -> bool:
            pips = [
                {'address': 0x6000 + i * 0x200, 'owner_slot': 0x7000 + i * 8, 'kind': 'container', 'name': f'pip{i}', 'own_visible': True}
                for i in range(len(frames_one_based))
            ]
            mem = {}
            for pip, frame_1b in zip(pips, frames_one_based):
                mem[(pip['address'], 8)] = vt_bytes
                mem[(pip['address'] + 0x110, 16)] = struct.pack('<QII', 0x9000, 0, frame_1b - 1)

            io = Mock()
            io.read.side_effect = lambda addr, size, *_a: mem[(addr, size)]
            io.read_many.side_effect = lambda keys: [mem[(k[0], k[1])] for k in keys]

            graph = Mock(spec=['io', 'base', 'nodes', 'menu'])
            graph.io = io
            graph.base = module_base
            graph.nodes = {0x5000: pip_cont_node}
            graph.menu = Mock()
            graph.menu.children.return_value = pips
            return _has_visible_red_descent_pip(graph, {'display': 0x5000}, cache=None)

        # 5-pip stack: [0:+ascent_red, 1:+ascent, 2:zero, 3:-descent, 4:-descent_red]
        # Hovering at 0 m/s: danger-zone pips sit at frame 2 (unlit red background) => NOT danger!
        self.assertFalse(_eval_stack([2, 1, 3, 1, 2]))
        # Climbing fast (ascent danger pip at frame 4, descent danger pip unlit at frame 2) => NOT descent danger!
        self.assertFalse(_eval_stack([4, 3, 3, 1, 2]))
        # Normal gentle descent (non-danger descent pip lit at frame 3, red pip unlit at frame 2) => NOT danger!
        self.assertFalse(_eval_stack([2, 1, 1, 3, 2]))
        # Genuine excessive descent (bottom descent danger pip lit at frame 4) => DANGER!
        self.assertTrue(_eval_stack([2, 1, 1, 3, 4]))

    def test_hud_telemetry_combat_target_extensions_and_formatting(self):
        from native.hubs.scaleform.models import HudTelemetrySnapshot
        from native.hubs.scaleform.hud.telemetry_format import format_hud_telemetry
        from native.hubs.scaleform.hud.telemetry import read_hud_telemetry
        from unittest.mock import Mock, patch

        default_snap = HudTelemetrySnapshot()
        self.assertIsNone(default_snap.target_shield_state)
        self.assertIsNone(default_snap.target_shield_pct)
        self.assertIsNone(default_snap.target_hull_text)
        self.assertEqual(default_snap.target_info_lines, ())
        self.assertIsNone(default_snap.target_module_name)
        self.assertIsNone(default_snap.target_module_health)
        self.assertIsNone(default_snap.legal_plate_text)
        rec = default_snap.to_record()
        for k in (
            'target_shield_state',
            'target_shield_pct',
            'target_hull_text',
            'target_info_lines',
            'target_module_name',
            'target_module_health',
            'legal_plate_text',
        ):
            self.assertIn(k, rec)

        class _FakeSession:
            game = {'pid': 1234, 'creation': 133000000000000000, 'path': r'C:\Games\EliteDangerous64.exe'}
            build_id = __import__('native.hubs.scaleform.constants', fromlist=['BUILD_ID']).BUILD_ID
            module_base = 0x1000
            def begin(self, *a, **k): pass

        def _run_combat(
            topic,
            *,
            sh_pct_txt=None,
            sh_rec_txt=None,
            sh_off_txt=None,
            clip_sub=None,
            hull_txt='64%',
            info_raw='CMDR Pirate\nWANTED\nExpert\nCrimson Raiders',
            mod_name='Power Plant',
            mod_hp='42%',
            sys_targeted=True,
            mod_vis=True,
            legal_status='WANTED',
        ):
            refs = {
                (1, '_content'): {'as3': 2, 'own_visible': True},
                (2, 'targetPanel'): {'as3': 3, 'own_visible': True},
                (3, 'info'): {'as3': 31, 'own_visible': True, 'text': info_raw},
                (3, 'moduleHealth'): {'as3': 32, 'own_visible': mod_vis},
                (2, 'targetShields'): {'as3': 4, 'own_visible': True},
                (4, 'shields'): {'as3': 41, 'own_visible': True},
                (41, '_currentShieldClip'): {'as3': 42, 'own_visible': True},
                (2, 'targetHullIndicator'): {'as3': 5, 'own_visible': True},
                (2, 'legalPlate'): {'as3': 6, 'own_visible': True},
                (6, 'content'): {'as3': 61, 'own_visible': True},
            }
            if clip_sub is not None:
                refs[(42, clip_sub)] = {'as3': 43, 'own_visible': True}
            texts = {
                (3, 'distance'): '1.2km',
                (3, 'shipName'): 'Viper MkIII',
                (3, 'typeName'): 'Viper MkIII',
                (32, 'moduleName'): mod_name,
                (32, 'sysHealthNum'): mod_hp,
                (41, 'percentageLabelField'): sh_pct_txt,
                (41, 'rechargingLabelField'): sh_rec_txt,
                (41, 'offLabelField'): sh_off_txt,
                (5, '_valueField'): hull_txt,
                (61, 'status'): legal_status,
            }
            fields = {(3, '_systemTargeted'): sys_targeted}
            touched: list[str] = []

            def _fake_ref(_g, obj, fld, _c, **_kw):
                touched.append(fld)
                return refs.get((obj['as3'], fld))

            fake_graph = Mock()
            fake_graph.nodes = {}
            fake_graph.from_display.return_value = {'as3': 1}
            with patch('native.hubs.scaleform.hud.telemetry.read_ui_scheduler_components', return_value={'components': [0]}), \
                 patch('native.hubs.scaleform.hud.telemetry._read_registered_resources_fast', return_value={'settled': True, 'manager': '0x10', 'resources': [{'resource': '0x100', 'node': '0x200'}]}), \
                 patch('native.hubs.scaleform.hud.telemetry._read_resource_chain_fast', return_value={'root': '0x300', 'root_owner_slot': '0x301'}), \
                 patch('native.hubs.scaleform.hud.telemetry.DiscoveryPacket', return_value=fake_graph), \
                 patch('native.hubs.scaleform.hud.telemetry._cached_class_name', return_value='CockpitGaugePanelApp'), \
                 patch('native.hubs.scaleform.memory._read_reference_fast', side_effect=_fake_ref), \
                 patch('native.hubs.scaleform.hud.telemetry._read_reference_fast', side_effect=_fake_ref), \
                 patch('native.hubs.scaleform.hud.telemetry._read_text_ref', side_effect=lambda _g, obj, fld, _c: texts.get((obj['as3'], fld))), \
                 patch('native.hubs.scaleform.hud.telemetry._read_field_fast', side_effect=lambda _g, obj, fld, _k, _c: fields.get((obj['as3'], fld))), \
                 patch('native.hubs.scaleform.hud.telemetry._read_number_field', return_value=None), \
                 patch('native.hubs.scaleform.hud.telemetry._finish_packet', return_value={'validated': True, 'identity_and_file_verified_at_end': True}):
                snap = read_hud_telemetry(_FakeSession(), game=_FakeSession.game, topic=topic)
            return snap, touched

        # 1. Active shield pct + hull + multi-line info + moduleHealth + legalPlate via topic='combat'
        snap_active, touched = _run_combat('combat', sh_pct_txt='78%')
        self.assertEqual(snap_active.target_name, 'CMDR Pirate')
        self.assertEqual(snap_active.target_type, 'Viper MkIII')
        self.assertEqual(snap_active.target_distance, '1.2km')
        self.assertEqual(snap_active.target_shield_state, 'active')
        self.assertEqual(snap_active.target_shield_pct, 78)
        self.assertEqual(snap_active.target_hull_text, '64%')
        self.assertEqual(snap_active.target_info_lines, ('CMDR Pirate', 'WANTED', 'Expert', 'Crimson Raiders'))
        self.assertEqual(snap_active.target_module_name, 'Power Plant')
        self.assertEqual(snap_active.target_module_health, '42%')
        self.assertEqual(snap_active.legal_plate_text, 'WANTED')
        for forbidden in ('heat', 'shields', 'playerHullIndicator', 'cruisePanel', 'dockingInfo', 'locationPanel'):
            # Note: inner targetShields.shields is allowed; verify cockpit-only fields weren't touched
            if forbidden != 'shields':
                self.assertNotIn(forbidden, touched)

        # 2. Shield clip states: overcharge, recharging, off + _systemTargeted=False hides stale module health
        snap_ov, _ = _run_combat('target', clip_sub='overcharge', sys_targeted=False)
        self.assertEqual(snap_ov.target_shield_state, 'overcharge')
        self.assertIsNone(snap_ov.target_shield_pct)
        self.assertIsNone(snap_ov.target_module_name)
        self.assertIsNone(snap_ov.target_module_health)

        snap_rec, _ = _run_combat('target', clip_sub='recharging')
        self.assertEqual(snap_rec.target_shield_state, 'recharging')

        snap_off, _ = _run_combat('target', sh_off_txt='OFFLINE', mod_vis=False)
        self.assertEqual(snap_off.target_shield_state, 'off')
        self.assertIsNone(snap_off.target_module_name)

        # 3. Formatting in KO and EN preserves original game text verbatim
        with use_language('ko'):
            ko_out = format_hud_telemetry(snap_active, 'combat')
            self.assertIn('CMDR Pirate', ko_out)
            self.assertIn('Viper MkIII', ko_out)
            self.assertIn('WANTED', ko_out)
            self.assertIn('표적 보호막 78%', ko_out)
            self.assertIn('표적 선체 64%', ko_out)
            self.assertIn('하위 표적 Power Plant 42%', ko_out)
            self.assertIn('법적 상태 WANTED', ko_out)
            self.assertEqual(format_hud_telemetry(None, 'combat'), '표적 전투 정보 확인 불가')

        with use_language('en'):
            en_out = format_hud_telemetry(snap_active, 'target')
            self.assertIn('CMDR Pirate', en_out)
            self.assertIn('Target shields 78%', en_out)
            self.assertIn('Target hull 64%', en_out)
            self.assertIn('Sub-target Power Plant 42%', en_out)
            self.assertIn('Legal status WANTED', en_out)
            self.assertEqual(format_hud_telemetry(None, 'target'), 'Target combat info unavailable')

    def test_weapon_states_table_and_read_combat_hud(self):
        from native.hubs.scaleform.models import (
            CombatHudSnapshot,
            TargetSightSnapshot,
            UISessionCache,
            WeaponSlotSnapshot,
        )
        from native.hubs.scaleform.hud.combat import WEAPON_STATES, read_combat_hud
        from unittest.mock import Mock, patch

        # 1. Verify full 0..27 WeaponStates table from harvested CockpitHUDRingApp.abc.json
        self.assertEqual(set(WEAPON_STATES.keys()), set(range(28)))
        self.assertEqual(WEAPON_STATES[0], 'STATUS_IDLE')
        self.assertEqual(WEAPON_STATES[3], 'STATUS_ACTIVE')
        self.assertEqual(WEAPON_STATES[5], 'STATUS_OUTOFAMMO')
        self.assertEqual(WEAPON_STATES[9], 'STATUS_THERMALOVERLOAD')
        self.assertEqual(WEAPON_STATES[14], 'STATUS_FIRING')
        self.assertEqual(WEAPON_STATES[19], 'STATUS_TRACKING')
        self.assertEqual(WEAPON_STATES[23], 'STATUS_ACTIVE_LOCKED_TARGET')
        self.assertEqual(WEAPON_STATES[27], 'STATUS_CHARGING')

        class _FakeSession:
            game = {'pid': 2222, 'creation': 133000000000000000, 'path': r'C:\Games\EliteDangerous64.exe'}
            build_id = __import__('native.hubs.scaleform.constants', fromlist=['BUILD_ID']).BUILD_ID
            module_base = 0x2000
            def begin(self, *a, **k): pass

        # Display nodes for CockpitHUDRingApp (_arc + _utilityContainer) and TargetSightsApp indicators
        arc_node = {'address': 0x400, 'owner_slot': 0x400, 'kind': 'container', 'name': '_arc', 'own_visible': True}
        hp1_node = {'address': 0x401, 'owner_slot': 0x401, 'kind': 'container', 'name': 'hp1', 'own_visible': True}
        hp2_node = {'address': 0x402, 'owner_slot': 0x402, 'kind': 'container', 'name': 'hp2', 'own_visible': True}
        hp_hidden = {'address': 0x403, 'owner_slot': 0x403, 'kind': 'container', 'name': 'hpHidden', 'own_visible': True}
        util_node = {'address': 0x410, 'owner_slot': 0x410, 'kind': 'container', 'name': '_utilityContainer', 'own_visible': True}
        uhp1_node = {'address': 0x411, 'owner_slot': 0x411, 'kind': 'container', 'name': 'uhp1', 'own_visible': True}

        med_node = {'address': 0x500, 'owner_slot': 0x500, 'kind': 'container', 'name': '_mediumIndicators', 'own_visible': True}
        sml_node = {'address': 0x510, 'owner_slot': 0x510, 'kind': 'container', 'name': '_smallIndicators', 'own_visible': True}
        beam_node = {'address': 0x501, 'owner_slot': 0x501, 'kind': 'container', 'name': 'beam', 'own_visible': True}
        msl_node = {'address': 0x502, 'owner_slot': 0x502, 'kind': 'container', 'name': 'msl', 'own_visible': True}
        lead_node = {'address': 0x511, 'owner_slot': 0x511, 'kind': 'container', 'name': 'lead', 'own_visible': True}
        subt_node = {'address': 0x512, 'owner_slot': 0x512, 'kind': 'container', 'name': 'subt', 'own_visible': True}
        hid_lead = {'address': 0x513, 'owner_slot': 0x513, 'kind': 'container', 'name': 'hidLead', 'own_visible': False}

        children_map = {
            0x400: [hp1_node, hp2_node, hp_hidden],
            0x410: [uhp1_node],
            0x500: [beam_node, msl_node],
            0x510: [lead_node, subt_node, hid_lead],
        }
        cls_map = {
            0x300: 'CockpitHUDRingApp',
            0x310: 'TargetSightsApp',
            0x401: 'components::Hardpoint',
            0x402: 'CockpitHUDRing_fla::HardpointRhs_19',
            0x403: 'components::Hardpoint',
            0x411: 'components::UtilityHardpoint',
            0x501: 'components::BeamGunsight',
            0x502: 'components::MissileGunsight',
            0x511: 'components::LeadingSight',
            0x512: 'components::SubTargetBox',
            0x513: 'components::LeadingSight',
            0x602: 'MissileGunsightLocked',
        }
        refs = {
            (0x300, '_arc'): {'as3': 0x400, 'display': 0x400, 'owner_slot': 0x400, 'own_visible': True},
            (0x300, '_utilityContainer'): {'as3': 0x410, 'display': 0x410, 'owner_slot': 0x410, 'own_visible': True},
            (0x401, 'lhs'): {'as3': 0x421, 'own_visible': True},
            (0x421, 'trackingIcon'): {'as3': 0x431, 'own_visible': True},
            (0x402, 'trackingIcon'): {'as3': 0x432, 'own_visible': False},
            (0x411, 'lhs'): {'as3': 0x441, 'own_visible': True},
            (0x310, '_mediumIndicators'): {'as3': 0x500, 'display': 0x500, 'owner_slot': 0x500, 'own_visible': True},
            (0x310, '_smallIndicators'): {'as3': 0x510, 'display': 0x510, 'owner_slot': 0x510, 'own_visible': True},
            (0x501, '_current'): {'as3': 0x601, 'own_visible': True},
            (0x502, 'locking'): {'as3': 0x603, 'own_visible': False},
            (0x502, 'locked'): {'as3': 0x604, 'own_visible': True},
            (0x502, '_current'): {'as3': 0x602, 'own_visible': True},
        }
        fields = {
            (0x300, '_analysisMode'): False,
            (0x300, '_showFiregroupWarning'): False,
            (0x401, '_activeSide'): 0,
            (0x401, '_currentStatus'): 14,
            (0x401, '_blockedByUIMode'): False,
            (0x401, '_analysisMode'): False,
            (0x402, '_currentStatus'): 9,
            (0x402, '_blockedByUIMode'): True,
            (0x403, '_hiding'): True,
            (0x411, 'components:UtilityItem::_activeSide'): 0,
            (0x411, 'components:UtilityItem::_currentStatus'): 5,
            (0x501, '_state'): 14,
            (0x501, '_firing'): True,
            (0x502, '_state'): 23,
            (0x502, '_firing'): False,
        }
        strings = {
            (0x401, '_currentStatusStr'): 'FIRING',
            (0x402, '_currentStatusStr'): 'THERMAL OVERLOAD',
            (0x411, '_currentStatusStr'): 'OUT OF AMMO',
        }
        texts = {
            (0x300, 'firegroupLhs'): '1',
            (0x300, 'firegroupRhs'): '2',
            (0x401, '_lhsNameWrapper'): '2G Multi-cannon',
            (0x402, 'nameWrapper'): '2F Pulse Laser',
            (0x411, '_lhsNameWrapper'): 'Chaff Launcher',
            (0x601, 'lockText'): 'LOCK',
        }
        fake_graph = Mock()
        fake_graph.nodes = {
            0x400: arc_node,
            0x410: util_node,
            0x500: med_node,
            0x510: sml_node,
        }
        fake_graph.menu = Mock()
        fake_graph.menu.children.side_effect = lambda node: children_map.get(node['address'], ())
        fake_graph.from_display.side_effect = lambda addr, _slot: {'as3': addr, 'own_visible': True}

        chains = {
            0x100: {'root': '0x300', 'root_owner_slot': '0x301'},
            0x101: {'root': '0x310', 'root_owner_slot': '0x311'},
        }
        cache = UISessionCache(0x2000)

        with patch('native.hubs.scaleform.hud.combat.read_ui_scheduler_components', return_value={'components': [0]}), \
             patch('native.hubs.scaleform.hud.combat._read_registered_resources_fast', return_value={
                 'settled': True, 'manager': '0x10',
                 'resources': [
                     {'resource': '0x100', 'node': '0x200'},
                     {'resource': '0x101', 'node': '0x210'},
                 ],
             }), \
             patch('native.hubs.scaleform.hud.combat._read_resource_chain_fast', side_effect=lambda _io, _mb, res, _s, _m: chains[res]), \
             patch('native.hubs.scaleform.hud.combat.DiscoveryPacket', return_value=fake_graph), \
             patch('native.hubs.scaleform.memory._cached_class_name', side_effect=lambda _g, obj, _c: cls_map.get(obj['as3'], '')), \
             patch('native.hubs.scaleform.hud.combat._cached_class_name', side_effect=lambda _g, obj, _c: cls_map.get(obj['as3'], '')), \
             patch('native.hubs.scaleform.hud.combat._read_reference_fast', side_effect=lambda _g, obj, fld, _c, **_kw: refs.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._read_field_fast', side_effect=lambda _g, obj, fld, _k, _c: fields.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._read_string_field_fast', side_effect=lambda _g, obj, fld, _c: strings.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._read_text_ref', side_effect=lambda _g, obj, fld, _c: texts.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._finish_packet', return_value={'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 12}):
            snap = read_combat_hud(_FakeSession(), _FakeSession.game, cache=cache)

        self.assertIsInstance(snap, CombatHudSnapshot)
        self.assertTrue(snap.validated)
        self.assertFalse(snap.analysis_mode)
        self.assertFalse(snap.show_firegroup_warning)
        self.assertEqual(snap.firegroup_lhs, '1')
        self.assertEqual(snap.firegroup_rhs, '2')
        self.assertEqual(len(snap.hardpoints), 2)  # hp_hidden skipped
        hp0, hp1 = snap.hardpoints
        self.assertIsInstance(hp0, WeaponSlotSnapshot)
        self.assertEqual(hp0.name, '2G Multi-cannon')
        self.assertEqual(hp0.side, 'left')
        self.assertEqual(hp0.status_code, 14)
        self.assertEqual(hp0.status_name, 'STATUS_FIRING')
        self.assertEqual(hp0.status_text, 'FIRING')
        self.assertFalse(hp0.blocked_by_ui_mode)
        self.assertTrue(hp0.tracking)
        self.assertEqual(hp1.name, '2F Pulse Laser')
        self.assertEqual(hp1.side, 'right')
        self.assertEqual(hp1.status_code, 9)
        self.assertEqual(hp1.status_name, 'STATUS_THERMALOVERLOAD')
        self.assertTrue(hp1.blocked_by_ui_mode)
        self.assertFalse(hp1.tracking)

        self.assertEqual(len(snap.utility_hardpoints), 1)
        uhp0 = snap.utility_hardpoints[0]
        self.assertTrue(uhp0.is_utility)
        self.assertEqual(uhp0.name, 'Chaff Launcher')
        self.assertEqual(uhp0.status_code, 5)
        self.assertEqual(uhp0.status_name, 'STATUS_OUTOFAMMO')
        self.assertEqual(uhp0.status_text, 'OUT OF AMMO')

        ts = snap.target_sights
        self.assertIsInstance(ts, TargetSightSnapshot)
        self.assertTrue(ts.leading_sight_visible)
        self.assertTrue(ts.subtarget_box_visible)
        self.assertEqual(ts.gunsight_state, 14)
        self.assertTrue(ts.gunsight_firing)
        self.assertEqual(ts.gunsight_lock_text, 'LOCK')
        self.assertFalse(ts.missile_locking)
        self.assertTrue(ts.missile_locked)

        rec = snap.to_record()
        self.assertEqual(len(rec['hardpoints']), 2)
        self.assertEqual(len(rec['utility_hardpoints']), 1)
        self.assertTrue(rec['target_sights']['missile_locked'])

        # 2. Verify include_target_sights=False reads CockpitHUDRingApp cleanly without scanning TargetSightsApp
        with patch('native.hubs.scaleform.hud.combat.read_ui_scheduler_components', return_value={'components': [0]}), \
             patch('native.hubs.scaleform.hud.combat._read_registered_resources_fast', return_value={
                 'settled': True, 'manager': '0x10',
                 'resources': [
                     {'resource': '0x100', 'node': '0x200'},
                     {'resource': '0x101', 'node': '0x210'},
                 ],
             }), \
             patch('native.hubs.scaleform.hud.combat._read_resource_chain_fast', side_effect=lambda _io, _mb, res, _s, _m: chains[res]), \
             patch('native.hubs.scaleform.hud.combat.DiscoveryPacket', return_value=fake_graph), \
             patch('native.hubs.scaleform.memory._cached_class_name', side_effect=lambda _g, obj, _c: cls_map.get(obj['as3'], '')), \
             patch('native.hubs.scaleform.hud.combat._cached_class_name', side_effect=lambda _g, obj, _c: cls_map.get(obj['as3'], '')), \
             patch('native.hubs.scaleform.hud.combat._read_reference_fast', side_effect=lambda _g, obj, fld, _c, **_kw: refs.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._read_field_fast', side_effect=lambda _g, obj, fld, _k, _c: fields.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._read_string_field_fast', side_effect=lambda _g, obj, fld, _c: strings.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._read_text_ref', side_effect=lambda _g, obj, fld, _c: texts.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._finish_packet', return_value={'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 6}):
            ring_only = read_combat_hud(
                _FakeSession(), _FakeSession.game, cache=cache, include_target_sights=False,
            )
        self.assertIsInstance(ring_only, CombatHudSnapshot)
        self.assertEqual(len(ring_only.hardpoints), 2)
        self.assertFalse(ring_only.missile_locked)

        # 3. Verify _clean_hud_text rejects Scaleform placeholder punctuation ("...", "---", "…")
        from native.hubs.scaleform.dom import _clean_hud_text
        for placeholder in ('...', '…', '---', '-', ' . . . ', '$PLACEHOLDER;'):
            self.assertIsNone(_clean_hud_text(placeholder), placeholder)
        for valid in ('0', '38%', '1.8km', 'WANTED', 'PRIMARY A', '한글'):
            self.assertEqual(_clean_hud_text(valid), valid)

    def test_read_survival_hud_interdiction_scoop_notifications_hyperspace(self):
        from native.hubs.scaleform.models import (
            HyperspaceSystemInfo,
            SurvivalHudSnapshot,
            ToastNotification,
            UISessionCache,
        )
        from native.hubs.scaleform.hud.survival import read_survival_hud
        from unittest.mock import Mock, patch

        class _FakeSession:
            game = {'pid': 3333, 'creation': 133000000000000000, 'path': r'C:\Games\EliteDangerous64.exe'}
            build_id = __import__('native.hubs.scaleform.constants', fromlist=['BUILD_ID']).BUILD_ID
            module_base = 0x3000
            def begin(self, *a, **k): pass

        def _run_survival(*, interdict_vis=True, scoop_vis=True, ht_type=3, ht_vis=True):
            nc_node = {'address': 0x600, 'owner_slot': 0x600, 'kind': 'container', 'name': 'notificationContainer', 'own_visible': True}
            toast1 = {'address': 0x601, 'owner_slot': 0x601, 'kind': 'container', 'name': 'n1', 'own_visible': True}
            toast2_hid = {'address': 0x602, 'owner_slot': 0x602, 'kind': 'container', 'name': 'n2', 'own_visible': False}
            sm_node = {'address': 0x700, 'owner_slot': 0x700, 'kind': 'container', 'name': 'statsMenu', 'own_visible': True}
            stat1 = {'address': 0x701, 'owner_slot': 0x701, 'kind': 'container', 'name': 's1', 'own_visible': True}
            stat2 = {'address': 0x702, 'owner_slot': 0x702, 'kind': 'container', 'name': 's2', 'own_visible': True}

            children_map = {
                0x600: [toast1, toast2_hid],
                0x700: [stat1, stat2],
            }
            cls_map = {
                0x300: 'InterdictionApp',
                0x310: 'CockpitFuelScoopGaugeApp',
                0x320: 'NotificationsApp',
                0x330: 'CockpitInfoPanelApp',
            }
            refs = {
                (0x300, 'interdictionRing'): {'as3': 0x400, 'own_visible': interdict_vis},
                (0x310, 'content'): {'as3': 0x410, 'own_visible': scoop_vis},
                (0x410, 'fuelScoopPace'): {'as3': 0x411, 'own_visible': scoop_vis},
                (0x320, 'content'): {'as3': 0x420, 'own_visible': True},
                (0x420, 'notificationContainer'): {'as3': 0x600, 'display': 0x600, 'owner_slot': 0x600, 'own_visible': True},
                (0x420, '_pool'): {'as3': 0x600, 'display': 0x600, 'owner_slot': 0x600, 'own_visible': True},
                (0x330, 'content'): {'as3': 0x430, 'own_visible': True},
                (0x430, 'hyperspaceTimer'): {'as3': 0x431, 'own_visible': ht_vis},
                (0x431, 'systemInfo'): {'as3': 0x432, 'own_visible': ht_vis and ht_type != 0},
                (0x432, 'statsMenu'): {'as3': 0x700, 'display': 0x700, 'owner_slot': 0x700, 'own_visible': ht_vis and ht_type != 0},
            }
            nums = {
                (0x400, '_progress0'): 0.72,
                (0x400, '_progress1'): 0.35,
                (0x410, '_heatValue'): 0.64,
                (0x411, '_pace'): 0.85,
            }
            fields = {
                (0x601, '_colour'): 1,
                (0x601, '_showLegalIcon'): True,
                (0x431, '_type'): ht_type,
            }
            strings = {
                (0x601, '_label'): 'BOUNTY INCURRED',
                (0x601, '_description'): '400 CR Bounty by Federal Security',
                (0x431, '_message'): 'HYPERSPACE JUMP' if ht_type != 0 else None,
            }
            texts = {
                (0x410, 'fuelScoopActiveField'): 'FUEL SCOOPING',
                (0x410, 'fuelAmountField'): '342/s',
                (0x410, 'heatValueField'): '64%',
                (0x431, 'label'): '4' if ht_type != 0 else None,
                (0x431, 'warning'): 'ANARCHY' if ht_type != 0 else None,
                (0x431, 'abortLabel'): 'THROTTLE DOWN TO ABORT' if ht_type != 0 else None,
                (0x432, 'destinationSystem'): 'Deciat',
                (0x432, 'regionNameLabel'): 'Inner Orion Spur',
                (0x701, 'headingLabel'): 'SECURITY',
                (0x701, 'valueLabel'): 'ANARCHY',
                (0x702, 'headingLabel'): 'ALLEGIANCE',
                (0x702, 'valueLabel'): 'INDEPENDENT',
            }
            fake_graph = Mock()
            fake_graph.nodes = {0x600: nc_node, 0x700: sm_node}
            fake_graph.menu = Mock()
            fake_graph.menu.children.side_effect = lambda node: children_map.get(node['address'], ())
            fake_graph.from_display.side_effect = lambda addr, _slot: {'as3': addr, 'own_visible': True}

            chains = {
                0x100: {'root': '0x300', 'root_owner_slot': '0x301'},
                0x101: {'root': '0x310', 'root_owner_slot': '0x311'},
                0x102: {'root': '0x320', 'root_owner_slot': '0x321'},
                0x103: {'root': '0x330', 'root_owner_slot': '0x331'},
            }
            cache = UISessionCache(0x3000)

            with patch('native.hubs.scaleform.hud.survival.read_ui_scheduler_components', return_value={'components': [0]}), \
                 patch('native.hubs.scaleform.hud.survival._read_registered_resources_fast', return_value={
                     'settled': True, 'manager': '0x10',
                     'resources': [
                         {'resource': '0x100', 'node': '0x200'},
                         {'resource': '0x101', 'node': '0x210'},
                         {'resource': '0x102', 'node': '0x220'},
                         {'resource': '0x103', 'node': '0x230'},
                     ],
                 }), \
                 patch('native.hubs.scaleform.hud.survival._read_resource_chain_fast', side_effect=lambda _io, _mb, res, _s, _m: chains[res]), \
                 patch('native.hubs.scaleform.hud.survival.DiscoveryPacket', return_value=fake_graph), \
                 patch('native.hubs.scaleform.memory._cached_class_name', side_effect=lambda _g, obj, _c: cls_map.get(obj['as3'], '')), \
                 patch('native.hubs.scaleform.hud.survival._cached_class_name', side_effect=lambda _g, obj, _c: cls_map.get(obj['as3'], '')), \
                 patch('native.hubs.scaleform.hud.survival._read_reference_fast', side_effect=lambda _g, obj, fld, _c, **_kw: refs.get((obj['as3'], fld))), \
                 patch('native.hubs.scaleform.hud.survival._read_field_fast', side_effect=lambda _g, obj, fld, _k, _c: fields.get((obj['as3'], fld))), \
                 patch('native.hubs.scaleform.hud.survival._read_number_field', side_effect=lambda _g, obj, fld, _c: nums.get((obj['as3'], fld))), \
                 patch('native.hubs.scaleform.hud.survival._read_string_field_fast', side_effect=lambda _g, obj, fld, _c: strings.get((obj['as3'], fld))), \
                 patch('native.hubs.scaleform.hud.survival._read_text_ref', side_effect=lambda _g, obj, fld, _c: texts.get((obj['as3'], fld))), \
                 patch('native.hubs.scaleform.hud.survival._finish_packet', return_value={'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 9}):
                return read_survival_hud(_FakeSession(), {'game': _FakeSession.game}, cache=cache)

        # 1. All four survival HUDs active
        snap = _run_survival(interdict_vis=True, scoop_vis=True, ht_type=3, ht_vis=True)
        self.assertIsInstance(snap, SurvivalHudSnapshot)
        self.assertTrue(snap.validated)
        self.assertTrue(snap.interdiction_active)
        self.assertAlmostEqual(snap.interdiction_escape_progress, 0.72)
        self.assertAlmostEqual(snap.interdiction_tether_progress, 0.35)
        self.assertTrue(snap.fuel_scoop_active)
        self.assertEqual(snap.fuel_scoop_active_text, 'FUEL SCOOPING')
        self.assertEqual(snap.fuel_scoop_rate_text, '342/s')
        self.assertEqual(snap.fuel_scoop_heat_text, '64%')
        self.assertAlmostEqual(snap.fuel_scoop_heat_value, 0.64)
        self.assertAlmostEqual(snap.fuel_scoop_pace, 0.85)
        # Toast deduplicated across notificationContainer & _pool, hidden toast skipped
        self.assertEqual(len(snap.notifications), 1)
        toast = snap.notifications[0]
        self.assertIsInstance(toast, ToastNotification)
        self.assertEqual(toast.label, 'BOUNTY INCURRED')
        self.assertEqual(toast.description, '400 CR Bounty by Federal Security')
        self.assertEqual(toast.colour, 1)
        self.assertEqual(toast.colour_name, 'RED')
        self.assertTrue(toast.show_legal_icon)

        hs = snap.hyperspace_info
        self.assertIsInstance(hs, HyperspaceSystemInfo)
        self.assertEqual(hs.timer_type, 3)
        self.assertEqual(hs.timer_type_name, 'TYPE_COUNTDOWN')
        self.assertEqual(hs.message, 'HYPERSPACE JUMP')
        self.assertEqual(hs.label, '4')
        self.assertEqual(hs.warning, 'ANARCHY')
        self.assertEqual(hs.abort_label, 'THROTTLE DOWN TO ABORT')
        self.assertEqual(hs.destination_system, 'Deciat')
        self.assertEqual(hs.region_name, 'Inner Orion Spur')
        self.assertEqual(hs.stats, ('SECURITY: ANARCHY', 'ALLEGIANCE: INDEPENDENT'))

        rec = snap.to_record()
        self.assertTrue(rec['interdiction_active'])
        self.assertEqual(rec['hyperspace_info']['destination_system'], 'Deciat')
        self.assertEqual(len(rec['notifications']), 1)

        # 2. Hidden interdiction, hidden fuel scoop, and TYPE_OFF hyperspace fail-closed cleanly
        idle = _run_survival(interdict_vis=False, scoop_vis=False, ht_type=0, ht_vis=True)
        self.assertFalse(idle.interdiction_active)
        self.assertIsNone(idle.interdiction_escape_progress)
        self.assertIsNone(idle.interdiction_tether_progress)
        self.assertFalse(idle.fuel_scoop_active)
        self.assertIsNone(idle.fuel_scoop_rate_text)
        self.assertIsNone(idle.hyperspace_info)

    def test_galaxy_map_lhs_drawers_route_sliders_search_labels_and_popups_ko_en(self):
        from native.hubs.scaleform.screens.map_ui import (
            _read_galaxy_map_item_details,
            _read_map_selection_fallback,
        )

        # 1. Toggled 1st-level & 2nd-level LHSMenuButton read open LHS panel header instead of '항목 없음',
        #    and an untoggled LHSMenuButton whose tooltip is still fading in does NOT emit '항목 없음'.
        nodes = {
            0x01: {'address': 0x01, 'owner_slot': 1, 'name': None, 'kind': 'container', 'own_visible': True},
            0x02: {'address': 0x02, 'owner_slot': 2, 'name': 'leftHandPanel', 'kind': 'container', 'own_visible': True},
            0x03: {'address': 0x03, 'owner_slot': 3, 'name': 'menuBtnsLevel0', 'kind': 'container', 'own_visible': True},
            0x04: {'address': 0x04, 'owner_slot': 4, 'name': None, 'kind': 'container', 'own_visible': True},  # 1st LHSMenuButton
            0x05: {'address': 0x05, 'owner_slot': 5, 'name': 'menuBtnsLevel1', 'kind': 'container', 'own_visible': True},
            0x06: {'address': 0x06, 'owner_slot': 6, 'name': None, 'kind': 'container', 'own_visible': True},  # MenuButtonsAndPanelListComponent
            0x07: {'address': 0x07, 'owner_slot': 7, 'name': 'menuButtonsList', 'kind': 'container', 'own_visible': True},
            0x08: {'address': 0x08, 'owner_slot': 8, 'name': None, 'kind': 'container', 'own_visible': True},  # 2nd LHSMenuButton
            0x09: {'address': 0x09, 'owner_slot': 9, 'name': 'panelsViewStack', 'kind': 'container', 'own_visible': True},
            0x0A: {'address': 0x0A, 'owner_slot': 10, 'name': 'gmCheckboxButtonsPanel', 'kind': 'container', 'own_visible': True},
            0x0B: {'address': 0x0B, 'owner_slot': 11, 'name': 'lhsHeader', 'kind': 'container', 'own_visible': True},
            0x0C: {'address': 0x0C, 'owner_slot': 12, 'name': 'mainHeadingLabel', 'kind': 'container', 'own_visible': True},
            0x0D: {'address': 0x0D, 'owner_slot': 13, 'name': 'headingLabel', 'kind': 'container', 'own_visible': True},
            0x0E: {'address': 0x0E, 'owner_slot': 14, 'name': 'tfMain', 'kind': 'text', 'own_visible': True},
            0x0F: {'address': 0x0F, 'owner_slot': 15, 'name': 'tfSub', 'kind': 'text', 'own_visible': True},
            0x10: {'address': 0x10, 'owner_slot': 16, 'name': 'lhsButtonDetailsComponent', 'kind': 'container', 'own_visible': False},
            0x11: {'address': 0x11, 'owner_slot': 17, 'name': 'toggleAllButton', 'kind': 'container', 'own_visible': True},
            0x12: {'address': 0x12, 'owner_slot': 18, 'name': 'tfToggle', 'kind': 'text', 'own_visible': True},
        }
        def _make_lhs_graph(*, focus_target: str, l0_toggled: bool = True):
            objs = {
                0x01: {'as3': 0x101, 'traits': 1, 'owner_slot': 1, 'display': 0x01, 'class': 'components::Content', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
                0x02: {'as3': 0x102, 'traits': 2, 'owner_slot': 2, 'display': 0x02, 'class': 'components::LeftHandPanel', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
                0x03: {'as3': 0x103, 'traits': 3, 'owner_slot': 3, 'display': 0x03, 'class': 'core.components::VDataPane', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': focus_target == 'l0'}},
                0x04: {'as3': 0x104, 'traits': 4, 'owner_slot': 4, 'display': 0x04, 'class': 'components.itemRenderers::LHSMenuButton', 'own_visible': True, 'values': {'_isFocused': focus_target == 'l0', '_enabled': True, '_toggled': l0_toggled}},
                0x05: {'as3': 0x105, 'traits': 5, 'owner_slot': 5, 'display': 0x05, 'class': 'core.components::VDataPane', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': focus_target in ('l1', 'panel')}},
                0x06: {'as3': 0x106, 'traits': 6, 'owner_slot': 6, 'display': 0x06, 'class': 'components::MenuButtonsAndPanelListComponent', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': focus_target in ('l1', 'panel')}},
                0x07: {'as3': 0x107, 'traits': 7, 'owner_slot': 7, 'display': 0x07, 'class': 'core.components::VDataPane', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': focus_target == 'l1'}},
                0x08: {'as3': 0x108, 'traits': 8, 'owner_slot': 8, 'display': 0x08, 'class': 'components.itemRenderers::LHSMenuButton', 'own_visible': True, 'values': {'_isFocused': focus_target == 'l1', '_enabled': True, '_toggled': True}},
                0x09: {'as3': 0x109, 'traits': 9, 'owner_slot': 9, 'display': 0x09, 'class': 'core.components::ViewStack', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': focus_target == 'panel', '_visibleIndex': 0}},
                0x0A: {'as3': 0x10A, 'traits': 10, 'owner_slot': 10, 'display': 0x0A, 'class': 'components.leftHandPanels::GMCheckboxButtonListComponent', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': focus_target == 'panel'}},
                0x0B: {'as3': 0x10B, 'traits': 11, 'owner_slot': 11, 'display': 0x0B, 'class': 'components::LHSHeaderDetails', 'own_visible': True, 'values': {}},
                0x0C: {'as3': 0x10C, 'traits': 12, 'owner_slot': 12, 'display': 0x0C, 'class': 'core.components::Label', 'own_visible': True, 'values': {}},
                0x0D: {'as3': 0x10D, 'traits': 12, 'owner_slot': 13, 'display': 0x0D, 'class': 'core.components::Label', 'own_visible': True, 'values': {}},
                0x10: {'as3': 0x110, 'traits': 13, 'owner_slot': 16, 'display': 0x10, 'class': 'components::LHSButtonDetailsComponent', 'own_visible': False, 'values': {}},
                0x11: {'as3': 0x111, 'traits': 14, 'owner_slot': 17, 'display': 0x11, 'class': 'core.components::Button', 'own_visible': True, 'values': {'_isFocused': focus_target == 'panel', '_enabled': True}},
            }
            refs = {
                (0x101, 'lhsButtonDetailsComponent'): objs[0x10],
                (0x101, 'leftHandPanel'): objs[0x02],
                (0x102, 'menuBtnsLevel1'): objs[0x05],
                (0x106, 'panelsViewStack'): objs[0x09],
                (0x10A, 'lhsHeader'): objs[0x0B],
                (0x10B, 'mainHeadingLabel'): objs[0x0C],
                (0x10B, 'headingLabel'): objs[0x0D],
            }
            return _FakeGraph(
                nodes, objs,
                {
                    0x01: [nodes[0x02], nodes[0x10]],
                    0x02: [nodes[0x03], nodes[0x05]],
                    0x03: [nodes[0x04]],
                    0x05: [nodes[0x06]],
                    0x06: [nodes[0x07], nodes[0x09]],
                    0x07: [nodes[0x08]],
                    0x09: [nodes[0x0A]],
                    0x0A: [nodes[0x0B], nodes[0x11]],
                    0x0B: [nodes[0x0C], nodes[0x0D]],
                    0x0C: [nodes[0x0E]],
                    0x0D: [nodes[0x0F]],
                    0x11: [nodes[0x12]],
                },
                {0x0E: "Pilots' Federation", 0x0F: 'Allegiance', 0x12: 'Toggle All'},
                refs_map=refs,
            )

        hit_l0 = _walk_focus_tree(_make_lhs_graph(focus_target='l0', l0_toggled=True), nodes[0x01], root_class='MapUIApp')
        self.assertEqual(hit_l0['texts'], ("Pilots' Federation", 'Allegiance'))
        self.assertEqual(hit_l0['section_label'], 'Left panel')

        hit_l1 = _walk_focus_tree(_make_lhs_graph(focus_target='l1'), nodes[0x01], root_class='MapUIApp')
        self.assertEqual(hit_l1['texts'], ('Allegiance', "Pilots' Federation"))

        # Inside the open Allegiance drawer, section_label switches to 'Allegiance' instead of generic '좌측 도구'.
        hit_panel = _walk_focus_tree(_make_lhs_graph(focus_target='panel'), nodes[0x01], root_class='MapUIApp')
        self.assertEqual(hit_panel['section_label'], 'Allegiance')
        self.assertEqual(hit_panel['texts'], ('Toggle All',))

        # Untoggled LHSMenuButton while tooltip is fading in must NOT fall back to '항목 없음'.
        hit_fade = _walk_focus_tree(_make_lhs_graph(focus_target='l0', l0_toggled=False), nodes[0x01], root_class='MapUIApp')
        self.assertEqual(hit_fade['texts'], ())

        # 2. GMRouteSettingsComponent: cargoMassSlider (NavSlider) + localButton + jumpRangeLabels in KO and EN.
        rs_nodes = {
            0x20: {'address': 0x20, 'owner_slot': 1, 'name': 'leftHandPanel', 'kind': 'container', 'own_visible': True},
            0x21: {'address': 0x21, 'owner_slot': 2, 'name': None, 'kind': 'container', 'own_visible': True},
            0x22: {'address': 0x22, 'owner_slot': 3, 'name': 'lhsHeader', 'kind': 'container', 'own_visible': True},
            0x23: {'address': 0x23, 'owner_slot': 4, 'name': 'headingLabel', 'kind': 'container', 'own_visible': True},
            0x24: {'address': 0x24, 'owner_slot': 5, 'name': 'tfHdr', 'kind': 'text', 'own_visible': True},
            0x25: {'address': 0x25, 'owner_slot': 6, 'name': 'cargoMassSlider', 'kind': 'container', 'own_visible': True},
            0x26: {'address': 0x26, 'owner_slot': 7, 'name': 'labelField', 'kind': 'text', 'own_visible': True},
            0x27: {'address': 0x27, 'owner_slot': 8, 'name': 'jumpRangeLabels', 'kind': 'container', 'own_visible': True},
            0x28: {'address': 0x28, 'owner_slot': 9, 'name': 'tfRange', 'kind': 'text', 'own_visible': True},
            0x29: {'address': 0x29, 'owner_slot': 10, 'name': 'localButton', 'kind': 'container', 'own_visible': True},
            0x2A: {'address': 0x2A, 'owner_slot': 11, 'name': 'tfLocBtn', 'kind': 'text', 'own_visible': True},
            0x2B: {'address': 0x2B, 'owner_slot': 12, 'name': 'localLabel', 'kind': 'text', 'own_visible': True},
        }
        for lang, expected_cargo in (('ko', '화물 중량'), ('en', 'Cargo Mass')):
            with self.subTest(lang=lang), use_language(lang):
                rs_objs = {
                    0x20: {'as3': 0x220, 'traits': 1, 'owner_slot': 1, 'display': 0x20, 'class': 'components::LeftHandPanel', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
                    0x21: {'as3': 0x221, 'traits': 2, 'owner_slot': 2, 'display': 0x21, 'class': 'components.leftHandPanels::GMRouteSettingsComponent', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
                    0x22: {'as3': 0x222, 'traits': 3, 'owner_slot': 3, 'display': 0x22, 'class': 'components::LHSHeaderDetails', 'own_visible': True, 'values': {}},
                    0x23: {'as3': 0x223, 'traits': 4, 'owner_slot': 4, 'display': 0x23, 'class': 'core.components::Label', 'own_visible': True, 'values': {}},
                    0x25: {'as3': 0x225, 'traits': 5, 'owner_slot': 6, 'display': 0x25, 'class': 'components.itemRenderers::NavSlider', 'own_visible': True, 'values': {'_isFocused': True, '_enabled': True, '_currValue': 0.0, '_minValue': 0.0, '_maxValue': 2.0, '_decimalPlaces': 1}},
                    0x27: {'as3': 0x227, 'traits': 6, 'owner_slot': 8, 'display': 0x27, 'class': 'core.components::HBox', 'own_visible': True, 'values': {}},
                    0x29: {'as3': 0x229, 'traits': 7, 'owner_slot': 10, 'display': 0x29, 'class': 'core.components::Button', 'own_visible': True, 'values': {'_isFocused': False, '_enabled': True}},
                }
                rs_refs = {
                    (0x221, 'lhsHeader'): rs_objs[0x22],
                    (0x222, 'headingLabel'): rs_objs[0x23],
                    (0x221, 'jumpRangeLabels'): rs_objs[0x27],
                }
                g_rs = _FakeGraph(
                    rs_nodes, rs_objs,
                    {
                        0x20: [rs_nodes[0x21]],
                        0x21: [rs_nodes[0x22], rs_nodes[0x25], rs_nodes[0x27], rs_nodes[0x29], rs_nodes[0x2B]],
                        0x22: [rs_nodes[0x23]],
                        0x23: [rs_nodes[0x24]],
                        0x25: [rs_nodes[0x26]],
                        0x27: [rs_nodes[0x28]],
                        0x29: [rs_nodes[0x2A]],
                    },
                    {0x24: 'Route Settings', 0x26: '0.0 unit(s)', 0x28: 'Jump Range 7.56 Ly', 0x2A: 'Dromi', 0x2B: 'Current Location'},
                    refs_map=rs_refs,
                )
                hit_sl = _walk_focus_tree(g_rs, rs_nodes[0x20], root_class='MapUIApp')
                self.assertEqual(hit_sl['section_label'], 'Route Settings')
                self.assertEqual(hit_sl['texts'], (expected_cargo, '0.0 unit(s) (0%)'))
                self.assertIn('Jump Range 7.56 Ly', hit_sl['description'])

                # Focus localButton -> prepends sibling localLabel 'Current Location' before 'Dromi'.
                rs_objs[0x25]['values']['_isFocused'] = False
                rs_objs[0x29]['values']['_isFocused'] = True
                hit_loc = _walk_focus_tree(g_rs, rs_nodes[0x20], root_class='MapUIApp')
                self.assertEqual(hit_loc['texts'], ('Current Location', 'Dromi'))

        # 3. GMNameSearchComponent: _inInput editing state + child skin focus promotion + SearchResultButton section.
        sr_nodes = {
            0x30: {'address': 0x30, 'owner_slot': 1, 'name': 'gmNameSearchComponent', 'kind': 'container', 'own_visible': True},
            0x31: {'address': 0x31, 'owner_slot': 2, 'name': 'searchField', 'kind': 'container', 'own_visible': True},
            0x32: {'address': 0x32, 'owner_slot': 3, 'name': 'skin', 'kind': 'container', 'own_visible': True},
            0x35: {'address': 0x35, 'owner_slot': 6, 'name': 'textField', 'kind': 'text', 'own_visible': True},
            0x33: {'address': 0x33, 'owner_slot': 4, 'name': None, 'kind': 'container', 'own_visible': True},
            0x34: {'address': 0x34, 'owner_slot': 5, 'name': 'label', 'kind': 'text', 'own_visible': True},
        }
        sr_objs = {
            0x30: {'as3': 0x330, 'traits': 1, 'owner_slot': 1, 'display': 0x30, 'class': 'components::GMNameSearchComponent', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True, '_inInput': True, '_hasResults': True}},
            0x31: {'as3': 0x331, 'traits': 2, 'owner_slot': 2, 'display': 0x31, 'class': 'core.components::InputField', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True, '_text': 'Matet'}},
            0x32: {'as3': 0x332, 'traits': 3, 'owner_slot': 3, 'display': 0x32, 'class': 'elite.skins::InputFieldSkin', 'own_visible': True, 'values': {'_isFocused': True}},
            0x33: {'as3': 0x333, 'traits': 4, 'owner_slot': 4, 'display': 0x33, 'class': 'components.itemRenderers::SearchResultButton', 'own_visible': True, 'values': {'_isFocused': False, '_enabled': True}},
        }
        g_sr = _FakeGraph(
            sr_nodes, sr_objs,
            {0x30: [sr_nodes[0x31], sr_nodes[0x33]], 0x31: [sr_nodes[0x32]], 0x32: [sr_nodes[0x35]], 0x33: [sr_nodes[0x34]]},
            {0x35: 'Matet', 0x34: 'MATET'},
        )
        hit_edit = _walk_focus_tree(g_sr, sr_nodes[0x30], root_class='MapUIApp')
        self.assertTrue(hit_edit['is_text_input'])
        self.assertTrue(hit_edit['is_editing'])
        self.assertEqual(hit_edit['input_value'], 'Matet')
        self.assertIn('아래 키로 선택', hit_edit['description'])

        sr_objs[0x31]['values']['_isChildFocused'] = False
        sr_objs[0x32]['values']['_isFocused'] = False
        sr_objs[0x33]['values']['_isFocused'] = True
        for lang, sec_exp in (('ko', '검색 결과'), ('en', 'Search Results')):
            with self.subTest(lang=lang), use_language(lang):
                hit_res = _walk_focus_tree(g_sr, sr_nodes[0x30], root_class='MapUIApp')
                self.assertEqual(hit_res['section_label'], sec_exp)
                self.assertEqual(hit_res['texts'], ('MATET',))

        # 4. GalaxyMapLabelsApp ItemDetails + 3D canvas fallback (focused cursor & holding progress) in KO and EN.
        lbl_nodes = {
            0x40: {'address': 0x40, 'owner_slot': 1, 'name': '_itemUI', 'kind': 'container', 'own_visible': True},
            0x41: {'address': 0x41, 'owner_slot': 2, 'name': 'focusedItemDetails', 'kind': 'container', 'own_visible': True},
            0x42: {'address': 0x42, 'owner_slot': 3, 'name': 'selectedItemDetails', 'kind': 'container', 'own_visible': True},
        }
        lbl_objs = {
            0x40: {'as3': 0x440, 'traits': 1, 'owner_slot': 1, 'display': 0x40, 'class': 'components::ItemUI', 'own_visible': True, 'values': {}},
            0x41: {'as3': 0x441, 'traits': 2, 'owner_slot': 2, 'display': 0x41, 'class': 'components::ItemDetails', 'own_visible': True, 'values': {'_desiredVisiblity': True, '_label': 'MATET', '_tooltipLabel': 'Hold to plot route', '_progressAmount': 0.45}},
            0x42: {'as3': 0x442, 'traits': 2, 'owner_slot': 3, 'display': 0x42, 'class': 'components::ItemDetails', 'own_visible': False, 'values': {'_desiredVisiblity': False, '_label': 'OLD'}},
        }
        g_lbl = _FakeGraph(
            lbl_nodes, lbl_objs, {}, {},
            refs_map={(0x440, 'focusedItemDetails'): lbl_objs[0x41], (0x440, 'selectedItemDetails'): lbl_objs[0x42]},
        )
        foc_det = _read_galaxy_map_item_details(g_lbl, lbl_objs[0x40], 'focusedItemDetails', None)
        self.assertEqual(foc_det, {'label': 'MATET', 'tooltip': 'Hold to plot route', 'holding_active': True})
        self.assertIsNone(_read_galaxy_map_item_details(g_lbl, lbl_objs[0x40], 'selectedItemDetails', None))

        c_nodes = {0x50: {'address': 0x50, 'owner_slot': 1, 'name': None, 'kind': 'container', 'own_visible': True}}
        c_objs = {0x50: {'as3': 0x550, 'traits': 1, 'owner_slot': 1, 'display': 0x50, 'class': 'components::Content', 'own_visible': True, 'values': {}}}
        g_c = _FakeGraph(c_nodes, c_objs, {}, {})
        for lang, sec_exp, hold_exp in (('ko', '지도 커서', '길게 누르는 중'), ('en', 'Map cursor', 'Holding')):
            with self.subTest(lang=lang), use_language(lang):
                fb = _read_map_selection_fallback(
                    g_c, c_nodes[0x50], None, is_system_map=False,
                    labels_overlay={'focused': foc_det, 'selected': None, 'current': None},
                )
                self.assertEqual(fb[0], 'map_cursor')
                self.assertEqual(fb[1], sec_exp)
                self.assertEqual(fb[2], ('MATET', hold_exp, 'Hold to plot route'))

        # 5. BookmarkAddPopup & BookmarkManagementPopup extractors.
        bm_nodes = {
            0x60: {'address': 0x60, 'owner_slot': 1, 'name': 'addPopup', 'kind': 'container', 'own_visible': True},
            0x61: {'address': 0x61, 'owner_slot': 2, 'name': 'locationDetails', 'kind': 'container', 'own_visible': True},
            0x62: {'address': 0x62, 'owner_slot': 3, 'name': 'title', 'kind': 'text', 'own_visible': True},
            0x63: {'address': 0x63, 'owner_slot': 4, 'name': 'detail1', 'kind': 'text', 'own_visible': True},
            0x64: {'address': 0x64, 'owner_slot': 5, 'name': 'saveButton', 'kind': 'container', 'own_visible': True},
        }
        bm_objs = {
            0x60: {'as3': 0x660, 'traits': 1, 'owner_slot': 1, 'display': 0x60, 'class': 'components.bookmarks::BookmarkAddPopup', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x61: {'as3': 0x661, 'traits': 2, 'owner_slot': 2, 'display': 0x61, 'class': 'components.bookmarks::BookmarkLocationDetails', 'own_visible': True, 'values': {}},
            0x64: {'as3': 0x664, 'traits': 3, 'owner_slot': 5, 'display': 0x64, 'class': 'core.components::Button', 'own_visible': True, 'values': {'_isFocused': True, '_enabled': True}},
        }
        g_bm = _FakeGraph(
            bm_nodes, bm_objs,
            {0x60: [bm_nodes[0x61], bm_nodes[0x64]], 0x61: [bm_nodes[0x62], bm_nodes[0x63]]},
            {0x62: 'Dromi', 0x63: 'Mawson Dock'},
            refs_map={(0x660, 'locationDetails'): bm_objs[0x61]},
        )
        for lang, save_exp in (('ko', '저장'), ('en', 'Save')):
            with self.subTest(lang=lang), use_language(lang):
                hit_bm = _walk_focus_tree(g_bm, bm_nodes[0x60], root_class='MapUIApp')
                self.assertEqual(hit_bm['popup_label'], 'Add Bookmark')
                self.assertEqual(hit_bm['texts'], (save_exp,))
                self.assertIn('Dromi', hit_bm['description'])
                self.assertIn('Mawson Dock', hit_bm['description'])

        # 6. Toggled Map mode LHSMenuButton reads own Button._data dynamic properties (subLabel, label)
        #    even when tooltip is hidden and no LHS header is visible; and binary AS3 dynamic table reader works.
        from native.hubs.scaleform.memory import _AS3_DYNAMIC_OBJECT_VTABLE_RVA, _read_dynamic_object_strings
        import struct

        d_nodes = {
            0x70: {'address': 0x70, 'owner_slot': 1, 'name': None, 'kind': 'container', 'own_visible': True},
            0x71: {'address': 0x71, 'owner_slot': 2, 'name': 'leftHandPanel', 'kind': 'container', 'own_visible': True},
            0x72: {'address': 0x72, 'owner_slot': 3, 'name': None, 'kind': 'container', 'own_visible': True},
        }
        d_objs = {
            0x70: {'as3': 0x770, 'traits': 1, 'owner_slot': 1, 'display': 0x70, 'class': 'components::Content', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x71: {'as3': 0x771, 'traits': 2, 'owner_slot': 2, 'display': 0x71, 'class': 'components::LeftHandPanel', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x72: {'as3': 0x772, 'traits': 3, 'owner_slot': 3, 'display': 0x72, 'class': 'components.itemRenderers::LHSMenuButton', 'own_visible': True, 'values': {'_isFocused': True, '_enabled': True, '_toggled': True, '_data': {'subLabel': 'Map mode', 'label': "Pilots' Federation"}}},
        }
        g_d = _FakeGraph(d_nodes, d_objs, {0x70: [d_nodes[0x71]], 0x71: [d_nodes[0x72]]}, {})
        hit_mode = _walk_focus_tree(g_d, d_nodes[0x70], root_class='MapUIApp')
        self.assertEqual(hit_mode['texts'], ('Map mode', "Pilots' Federation"))
        self.assertIsNone(hit_mode['toggled'])
        self.assertTrue(hit_mode['expanded'])

        # Empty searchResultsList announces '검색 결과 없음' / 'No search results' instead of 'Search the galaxy...'.
        es_nodes = {
            0x80: {'address': 0x80, 'owner_slot': 1, 'name': 'gmNameSearchComponent', 'kind': 'container', 'own_visible': True},
            0x81: {'address': 0x81, 'owner_slot': 2, 'name': 'searchResultsList', 'kind': 'container', 'own_visible': True},
            0x82: {'address': 0x82, 'owner_slot': 3, 'name': 'placeholder', 'kind': 'text', 'own_visible': True},
        }
        es_objs = {
            0x80: {'as3': 0x880, 'traits': 1, 'owner_slot': 1, 'display': 0x80, 'class': 'components::GMNameSearchComponent', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x81: {'as3': 0x881, 'traits': 2, 'owner_slot': 2, 'display': 0x81, 'class': 'core.components::VList', 'own_visible': True, 'values': {'_isFocused': True, '_enabled': True}},
        }
        g_es = _FakeGraph(es_nodes, es_objs, {0x80: [es_nodes[0x82], es_nodes[0x81]]}, {0x82: 'Search the galaxy...'})
        for lang, sec_exp, txt_exp in (('ko', '검색 결과', '검색 결과 없음'), ('en', 'Search Results', 'No search results')):
            with self.subTest(lang=lang), use_language(lang):
                hit_es = _walk_focus_tree(g_es, es_nodes[0x80], root_class='MapUIApp')
                self.assertEqual(hit_es['section_label'], sec_exp)
                self.assertEqual(hit_es['texts'], (txt_exp,))

        # Binary layout test of _read_dynamic_object_strings against Scaleform AS3 Object hash table.
        base = 0x140000000
        btn_as3 = 0x20000000
        data_obj = 0x20001000
        table_addr = 0x20002000
        cap = 8
        bitmap_size = 8
        bitmap_end = table_addr + 0x40 + bitmap_size
        keys_addr = 0x20003000
        vals_addr = 0x20004000
        mem: dict[int, bytes] = {}

        def _put_snode(node_addr: int, chars_addr: int, text: str) -> None:
            raw_b = text.encode('utf-8')
            hdr = bytearray(40)
            struct.pack_into('<Q', hdr, 0, chars_addr)
            struct.pack_into('<I', hdr, 32, len(raw_b))
            mem[node_addr] = bytes(hdr)
            mem[chars_addr] = raw_b

        _put_snode(0x20005000, 0x20005100, 'label')
        _put_snode(0x20005200, 0x20005300, 'Allegiance')
        _put_snode(0x20005400, 0x20005500, 'subLabel')
        _put_snode(0x20005600, 0x20005700, "Pilots' Federation")

        # value_inline slot at btn_as3 + 0x40 -> kObject (0x0c), ptr=data_obj
        val_inline = bytearray(32)
        struct.pack_into('<I', val_inline, 0, 0x0c)
        struct.pack_into('<Q', val_inline, 16, data_obj)
        mem[btn_as3 + 0x40] = bytes(val_inline)

        obj_hdr = bytearray(0x38)
        struct.pack_into('<Q', obj_hdr, 0, base + _AS3_DYNAMIC_OBJECT_VTABLE_RVA)
        struct.pack_into('<Q', obj_hdr, 0x30, table_addr)
        mem[data_obj] = bytes(obj_hdr)

        thdr = bytearray(64)
        struct.pack_into('<I', thdr, 8, 2)
        struct.pack_into('<Q', thdr, 16, bitmap_end)
        struct.pack_into('<I', thdr, 24, cap)
        struct.pack_into('<Q', thdr, 32, keys_addr)
        struct.pack_into('<Q', thdr, 40, vals_addr)
        mem[table_addr] = bytes(thdr)
        mem[table_addr + 0x40] = struct.pack('<Q', 0b101)  # entries 0 and 2 occupied

        krows = bytearray(cap * 16)
        struct.pack_into('<Q', krows, 0 * 16 + 8, 0x20005000)
        struct.pack_into('<Q', krows, 2 * 16 + 8, 0x20005400)
        mem[keys_addr] = bytes(krows)

        vrows = bytearray(cap * 32)
        struct.pack_into('<I', vrows, 0 * 32, 0x0a)  # kString
        struct.pack_into('<Q', vrows, 0 * 32 + 16, 0x20005200)
        struct.pack_into('<I', vrows, 2 * 32, 0x0a)  # kString
        struct.pack_into('<Q', vrows, 2 * 32 + 16, 0x20005600)
        mem[vals_addr] = bytes(vrows)

        class _MemIO:
            def read(self, addr, size, _slot, _owner, _span):
                return mem[addr][:size]

        class _MemGraph:
            io = _MemIO()
            base = 0x140000000
            def ensure_catalog(self, traits, as3):
                return {'containers': [{'slots': [{'name': '_data', 'storage': 'value_inline', 'offset_or_index': 0x40}]}]}

        got = _read_dynamic_object_strings(
            _MemGraph(), {'as3': btn_as3, 'traits': 99, 'owner_slot': 0x10},
            '_data', ('subLabel', 'label'), None,
        )
        self.assertEqual(got, {'label': 'Allegiance', 'subLabel': "Pilots' Federation"})

        # Boolean properties: only the low byte counts, because the game leaves stale bytes above it.
        item = {'as3': btn_as3, 'traits': 99, 'owner_slot': 0x10}
        for raw_value, expected in ((0x384448_9D01, True), (0x384448_9D00, False), (0x384448_9D07, None)):
            struct.pack_into('<I', vrows, 2 * 32, 1)  # kBoolean
            struct.pack_into('<Q', vrows, 2 * 32 + 16, raw_value)
            mem[vals_addr] = bytes(vrows)
            flags = _read_dynamic_object_strings(
                _MemGraph(), item, '_data', ('subLabel', 'label'), None, scalars=True,
            )
            self.assertEqual(flags, {} if expected is None else {'subLabel': expected})
        # Integers use the low 4 bytes, with the same stale bytes above them. Row depth is a kUInt.
        for kind, raw_value, expected in ((2, 0x238_0000001C, 28), (2, 0x238_FFFFFFFF, -1), (3, 0x238_00000002, 2)):
            struct.pack_into('<I', vrows, 2 * 32, kind)
            struct.pack_into('<Q', vrows, 2 * 32 + 16, raw_value)
            mem[vals_addr] = bytes(vrows)
            self.assertEqual(
                _read_dynamic_object_strings(_MemGraph(), item, '_data', ('subLabel',), None, scalars=True),
                {'subLabel': expected},
            )
        # An Object found elsewhere, such as in an Array, is read by its address.
        self.assertEqual(
            _read_dynamic_object_strings(
                _MemGraph(), item, '', ('subLabel',), None, scalars=True, obj_ref=(data_obj, btn_as3 + 0x50),
            ),
            {'subLabel': 2},
        )
        self.assertEqual(
            _read_dynamic_object_strings(_MemGraph(), item, '_data', ('subLabel', 'label'), None),
            {'label': 'Allegiance'},
        )

    def test_cargo_list_row_scrolling_index_and_semantic_fields(self):
        from native.hubs.scaleform.hud.compass_math import _DISPLAY_GEOM_PTR_OFFSET
        import struct

        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': 'cargoPanel', 'kind': 'container', 'own_visible': True},
            0x15: {'address': 0x15, 'owner_slot': 0x2, 'name': 'defaultSubPanel', 'kind': 'container', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x3, 'name': '_list', 'kind': 'container', 'own_visible': True},
            0x25: {'address': 0x25, 'owner_slot': 0x4, 'name': '_content', 'kind': 'container', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 0x100, 'name': None, 'kind': 'container', 'own_visible': True},
            0x31: {'address': 0x31, 'owner_slot': 0x101, 'name': 'label', 'kind': 'text', 'own_visible': True},
            0x32: {'address': 0x32, 'owner_slot': 0x102, 'name': 'cost', 'kind': 'text', 'own_visible': True},
            0x33: {'address': 0x33, 'owner_slot': 0x103, 'name': 'quantity', 'kind': 'text', 'own_visible': True},
            0x34: {'address': 0x34, 'owner_slot': 0x104, 'name': 'detail', 'kind': 'text', 'own_visible': True},
            0x40: {'address': 0x40, 'owner_slot': 0x200, 'name': None, 'kind': 'container', 'own_visible': True},
            0x41: {'address': 0x41, 'owner_slot': 0x201, 'name': 'label', 'kind': 'text', 'own_visible': True},
            0x42: {'address': 0x42, 'owner_slot': 0x202, 'name': 'cost', 'kind': 'text', 'own_visible': True},
            0x43: {'address': 0x43, 'owner_slot': 0x203, 'name': 'quantity', 'kind': 'text', 'own_visible': True},
            0x44: {'address': 0x44, 'owner_slot': 0x204, 'name': 'detail', 'kind': 'text', 'own_visible': True},
            0x50: {'address': 0x50, 'owner_slot': 0x300, 'name': None, 'kind': 'container', 'own_visible': True},
            0x51: {'address': 0x51, 'owner_slot': 0x301, 'name': 'label', 'kind': 'text', 'own_visible': True},
            0x52: {'address': 0x52, 'owner_slot': 0x302, 'name': 'cost', 'kind': 'text', 'own_visible': True},
            0x53: {'address': 0x53, 'owner_slot': 0x303, 'name': 'quantity', 'kind': 'text', 'own_visible': True},
            0x54: {'address': 0x54, 'owner_slot': 0x304, 'name': 'detail', 'kind': 'text', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x1000, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'components.panels::CargoPanel', 'values': {}},
            0x15: {'as3': 0x1500, 'traits': 2, 'owner_slot': 0x2, 'display': 0x15, 'class': 'components.cargo::CargoDefaultSubPanel', 'values': {}},
            0x20: {
                'as3': 0x2000, 'traits': 3, 'owner_slot': 0x3, 'display': 0x20,
                'class': 'deprecated.elite.components::VerticleScrollingList',
                'values': {'_isFocused': False, '_firstVisibleRow': 2},
            },
            0x25: {'as3': 0x2500, 'traits': 4, 'owner_slot': 0x4, 'display': 0x25, 'class': 'flash.display::Sprite', 'values': {}},
            0x30: {'as3': 0x3000, 'traits': 5, 'owner_slot': 0x100, 'display': 0x30, 'class': 'components.cargo::CargoListRow', 'values': {'_isFocused': False}},
            0x40: {'as3': 0x4000, 'traits': 5, 'owner_slot': 0x200, 'display': 0x40, 'class': 'components.cargo::CargoListRow', 'values': {'_isFocused': True}},
            0x50: {'as3': 0x5000, 'traits': 5, 'owner_slot': 0x300, 'display': 0x50, 'class': 'components.cargo::CargoListRow', 'values': {'_isFocused': False}},
        }
        # Simulate recycled display-list order [0x50 (y=1200), 0x30 (y=0), 0x40 (y=600)]
        children = {
            0x10: [nodes[0x15]],
            0x15: [nodes[0x20]],
            0x20: [nodes[0x25]],
            0x25: [nodes[0x50], nodes[0x30], nodes[0x40]],
            0x30: [nodes[0x31], nodes[0x32], nodes[0x33], nodes[0x34]],
            0x40: [nodes[0x41], nodes[0x42], nodes[0x43], nodes[0x44]],
            0x50: [nodes[0x51], nodes[0x52], nodes[0x53], nodes[0x54]],
        }
        texts = {
            0x31: 'Encrypted Data Storage', 0x32: '8,313', 0x33: '1', 0x34: 'Mission',
            0x41: 'Encrypted Data Storage', 0x42: '8,313', 0x43: '1', 0x44: 'Mission',
            0x51: 'Encrypted Data Storage', 0x52: '8,313', 0x53: '1', 0x54: 'Mission',
        }
        geom_mem = {
            0x30 + _DISPLAY_GEOM_PTR_OFFSET: struct.pack('<Q', 0x9000),
            0x40 + _DISPLAY_GEOM_PTR_OFFSET: struct.pack('<Q', 0x9100),
            0x50 + _DISPLAY_GEOM_PTR_OFFSET: struct.pack('<Q', 0x9200),
            0x9000: struct.pack('<2i', 0, 0),
            0x9100: struct.pack('<2i', 0, 600),
            0x9200: struct.pack('<2i', 0, 1200),
        }

        class _GeomIO:
            def read(self, addr, size, _slot, _owner, _span):
                return geom_mem[addr][:size]

        g = _FakeGraph(nodes, as3, children, texts, {(0x2000, '_focusedChild'): as3[0x40]})
        g.io = _GeomIO()

        hit = _walk_focus_tree(g, nodes[0x10], root_class='CockpitInternalPanelApp')
        self.assertIsNotNone(hit)
        self.assertEqual(hit['section_label'], 'Inventory')
        # _firstVisibleRow (2) + visual rank of 0x40 (1, between y=0 and y=1200) = 3
        self.assertEqual(hit['focused_index'], 3)
        self.assertEqual(hit['texts'], ('Encrypted Data Storage', '1톤', '평균가 8,313 CR'))
        self.assertEqual(hit['description'], 'Mission')

    def test_cargo_filter_transfer_buttons_is_current_focus_and_eject_popup(self):
        # 1. FilterButtonSmall / TransferButton use _isCurrentFocus instead of _isFocused
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': 'cargoPanel', 'kind': 'container', 'own_visible': True},
            0x15: {'address': 0x15, 'owner_slot': 0x2, 'name': 'defaultSubPanel', 'kind': 'container', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x3, 'name': 'filterButton', 'kind': 'container', 'own_visible': True},
            0x21: {'address': 0x21, 'owner_slot': 0x4, 'name': 'labelField', 'kind': 'text', 'own_visible': True},
            0x30: {'address': 0x30, 'owner_slot': 0x5, 'name': 'transferButton', 'kind': 'container', 'own_visible': True},
        }
        as3 = {
            0x10: {'as3': 0x1000, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'components.panels::CargoPanel', 'values': {}},
            0x15: {'as3': 0x1500, 'traits': 2, 'owner_slot': 0x2, 'display': 0x15, 'class': 'components.cargo::CargoDefaultSubPanel', 'values': {}},
            0x20: {'as3': 0x2000, 'traits': 3, 'owner_slot': 0x3, 'display': 0x20, 'class': 'components.cargo::FilterButtonSmall', 'values': {'_isCurrentFocus': True}},
            0x30: {'as3': 0x3000, 'traits': 4, 'owner_slot': 0x5, 'display': 0x30, 'class': 'components.cargo::TransferButton', 'values': {'_isCurrentFocus': False}},
        }
        g = _FakeGraph(nodes, as3, {0x10: [nodes[0x15]], 0x15: [nodes[0x20], nodes[0x30]], 0x20: [nodes[0x21]]}, {0x21: 'Set Filters'})
        hit_filter = _walk_focus_tree(g, nodes[0x10], root_class='CockpitInternalPanelApp')
        self.assertIsNotNone(hit_filter)
        self.assertEqual(hit_filter['control_class'], 'components.cargo::FilterButtonSmall')
        self.assertEqual(hit_filter['texts'], ('Set Filters',))

        # Switch focus to transferButton (with no TextField text -> format_ui_focus resolves CONTROL_FALLBACK_LABELS)
        as3[0x20]['values']['_isCurrentFocus'] = False
        as3[0x30]['values']['_isCurrentFocus'] = True
        hit_transfer = _walk_focus_tree(g, nodes[0x10], root_class='CockpitInternalPanelApp')
        self.assertIsNotNone(hit_transfer)
        self.assertEqual(hit_transfer['control_class'], 'components.cargo::TransferButton')
        self.assertEqual(hit_transfer['control_name'], 'transferButton')
        snap_transfer = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitInternalPanelApp', screen_label='Internal Panel',
            section_name=hit_transfer['section_name'], section_label=hit_transfer['section_label'],
            popup_label=None, control_name=hit_transfer['control_name'], control_class=hit_transfer['control_class'],
            texts=hit_transfer['texts'],
        )
        self.assertIn('Transfer', format_ui_focus(snap_transfer))

        # 2. EjectCargoPopup surfaces popupHeader ('Encrypted Data Storage') and descriptionText
        ep_nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': None, 'kind': 'container', 'own_visible': True},
            0x11: {'address': 0x11, 'owner_slot': 0x2, 'name': 'popupHeader', 'kind': 'text', 'own_visible': True},
            0x12: {'address': 0x12, 'owner_slot': 0x3, 'name': 'descriptionText', 'kind': 'text', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x4, 'name': 'galaxyMapButton', 'kind': 'container', 'own_visible': True},
            0x21: {'address': 0x21, 'owner_slot': 0x5, 'name': 'label', 'kind': 'text', 'own_visible': True},
        }
        ep_as3 = {
            0x10: {'as3': 0x1000, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'components::EjectCargoPopup', 'values': {'_isFocused': False, '_isChildFocused': True}},
            0x20: {'as3': 0x2000, 'traits': 2, 'owner_slot': 0x4, 'display': 0x20, 'class': 'components::IconOnlyButton', 'values': {'_isFocused': True, '_enabled': True}},
        }
        g_ep = _FakeGraph(
            ep_nodes, ep_as3,
            {0x10: [ep_nodes[0x11], ep_nodes[0x12], ep_nodes[0x20]], 0x20: [ep_nodes[0x21]]},
            {0x11: 'Encrypted Data Storage', 0x12: 'Mission specific salvage.', 0x21: 'Galaxy Map Commodity'},
        )
        hit_ep = _walk_focus_tree(g_ep, ep_nodes[0x10], root_class='CockpitInternalPanelApp')
        self.assertIsNotNone(hit_ep)
        self.assertEqual(hit_ep['popup_label'], 'Eject Cargo: Encrypted Data Storage')
        self.assertEqual(hit_ep['texts'], ('Galaxy Map Commodity',))
        self.assertEqual(hit_ep['description'], 'Mission specific salvage.')

    def test_read_galaxy_map_labels_overlay_cold_cached_and_recycled_invalidation(self):
        from unittest.mock import Mock, patch
        from native.hubs.scaleform.screens.map_ui import _read_galaxy_map_labels_overlay

        fake_io = Mock()
        fake_io.read = Mock()
        fake_io.module_read = Mock()
        module_base = 0x2000

        # Two components: comp 0 has an unrelated app (MapUIApp), comp 1 has GalaxyMapLabelsApp.
        comp_groups = {
            0: {
                'settled': True,
                'manager': '0x10',
                'resources': [{'resource': '0x100', 'node': '0x200'}],
            },
            1: {
                'settled': True,
                'manager': '0x20',
                'resources': [
                    {'resource': '0x101', 'node': '0x210'},
                    {'resource': '0x102', 'node': '0x220'},
                ],
            },
        }
        chains = {
            0x100: {'root': '0x300', 'root_owner_slot': '0x301', 'holder': '0x500'},
            0x101: {'root': '0x310', 'root_owner_slot': '0x311', 'holder': '0x510'},
            0x102: {'root': '0x320', 'root_owner_slot': '0x321', 'holder': '0x520'},
        }
        cls_by_root = {
            0x300: 'MapUIApp',
            0x310: 'MainMenuApp',
            0x320: 'GalaxyMapLabelsApp',
        }
        focused_det = {
            'as3': 0x421, 'display': 0x421, 'own_visible': True,
        }
        item_ui_ref = {'as3': 0x420, 'display': 0x420, 'own_visible': True}

        refs = {
            (0x320, '_itemUI'): item_ui_ref,
            (0x420, 'focusedItemDetails'): focused_det,
        }
        fields = {
            (0x320, '_isOpen'): True,
            (0x421, '_desiredVisiblity'): True,
            (0x421, '_progressAmount'): 0.5,
        }
        strings = {
            (0x421, '_label'): 'DROMI',
            (0x421, '_tooltipLabel'): 'Hold to plot route',
        }

        fake_graph = Mock()
        fake_graph.nodes = {}
        from_display_calls: list[int] = []

        def _from_display(addr, _slot):
            from_display_calls.append(addr)
            return {'as3': addr, 'own_visible': True}

        fake_graph.from_display.side_effect = _from_display
        seen_comps: list[int] = []
        chain_calls: list[tuple[int, int, int]] = []

        def _fake_group(_io, _mb, comp):
            seen_comps.append(comp)
            return comp_groups[comp]

        def _fake_chain(_io, _mb, res, slot, mgr):
            chain_calls.append((res, slot, mgr))
            return chains[res]

        cache = UISessionCache(module_base)
        with patch('native.hubs.scaleform.screens.map_ui.read_ui_scheduler_components', return_value={'components': [0, 1]}), \
             patch('native.hubs.scaleform.screens.map_ui._read_registered_resources_fast', side_effect=_fake_group), \
             patch('native.hubs.scaleform.screens.map_ui._read_resource_chain_fast', side_effect=_fake_chain), \
             patch('native.hubs.scaleform.screens.map_ui.DiscoveryPacket', return_value=fake_graph), \
             patch('native.hubs.scaleform.screens.map_ui._cached_class_name', side_effect=lambda _g, obj, _c: cls_by_root.get(obj['as3'], '')), \
             patch('native.hubs.scaleform.screens.map_ui._read_field_fast', side_effect=lambda _g, obj, fld, _k, _c: fields.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.screens.map_ui._read_string_field_fast', side_effect=lambda _g, obj, fld, _c: strings.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.screens.map_ui._read_reference_fast', side_effect=lambda _g, obj, fld, _c, **_kw: refs.get((obj['as3'], fld))):
            # 1. Cold lookup discovers GalaxyMapLabelsApp in component 1 and caches component hint + resource metadata.
            res_cold = _read_galaxy_map_labels_overlay(fake_io, module_base, cache)
            self.assertIsNotNone(res_cold)
            self.assertEqual(
                res_cold['focused'],
                {'label': 'DROMI', 'tooltip': 'Hold to plot route', 'holding_active': True},
            )
            self.assertIsNone(res_cold['selected'])
            self.assertIsNone(res_cold['current'])
            self.assertEqual(seen_comps, [0, 1])
            self.assertEqual(cache.galaxy_map_labels_component_index, 1)
            self.assertEqual(cache.resource_classes[0x102], 'GalaxyMapLabelsApp')
            self.assertEqual(cache.resource_roots[0x102], 0x320)
            self.assertEqual(cache.resource_holders[0x102], 0x520)
            # Verify resource_owner_slot passed to _read_resource_chain_fast is row['node'] + 16.
            self.assertIn((0x102, 0x220 + 16, 0x20), chain_calls)

            # 2. Warm lookup uses cached component hint (checks comp 1 first) and skips comp 0 entirely.
            seen_comps.clear()
            from_display_calls.clear()
            res_warm = _read_galaxy_map_labels_overlay(fake_io, module_base, cache)
            self.assertIsNotNone(res_warm)
            self.assertEqual(res_warm['focused']['label'], 'DROMI')
            self.assertEqual(seen_comps, [1])
            # Sorted GalaxyMapLabelsApp resource (0x102) checked first without re-probing 0x101.
            self.assertEqual(from_display_calls, [0x320])

            # 3. Stale/recycled resource invalidation (LFH reuse):
            #    0x102 is recycled to another app (new root_addr), and 0x101 (previously cached MainMenuApp)
            #    is recycled to GalaxyMapLabelsApp with a new holder_addr!
            cache.class_names[0x999] = 'StaleTrait'
            chains[0x102] = {'root': '0x329', 'root_owner_slot': '0x32a', 'holder': '0x520'}
            cls_by_root[0x329] = 'StationMenu2App'
            chains[0x101] = {'root': '0x310', 'root_owner_slot': '0x311', 'holder': '0x519'}
            cls_by_root[0x310] = 'GalaxyMapLabelsApp'
            refs[(0x310, '_itemUI')] = item_ui_ref
            fields[(0x310, '_isOpen')] = True
            strings[(0x421, '_label')] = 'MATET'

            from_display_calls.clear()
            res_recycled = _read_galaxy_map_labels_overlay(fake_io, module_base, cache)
            self.assertIsNotNone(res_recycled)
            self.assertEqual(res_recycled['focused']['label'], 'MATET')
            # Both recycled resources had traits cleared and cache entries updated.
            self.assertNotIn(0x999, cache.class_names)
            self.assertEqual(cache.resource_classes[0x102], 'StationMenu2App')
            self.assertEqual(cache.resource_roots[0x102], 0x329)
            self.assertEqual(cache.resource_classes[0x101], 'GalaxyMapLabelsApp')
            self.assertEqual(cache.resource_holders[0x101], 0x519)

    def test_read_weapon_slot_preserves_explicit_unblocked_flag_under_firegroup_warning(self):
        from unittest.mock import Mock, patch
        from native.hubs.scaleform.hud.combat import _read_cockpit_hud_ring

        arc_node = {'address': 0x400, 'owner_slot': 0x400, 'kind': 'container', 'name': '_arc', 'own_visible': True}
        hp_blocked = {'address': 0x401, 'owner_slot': 0x401, 'kind': 'container', 'name': 'hpBlocked', 'own_visible': True}
        hp_unblocked = {'address': 0x402, 'owner_slot': 0x402, 'kind': 'container', 'name': 'hpUnblocked', 'own_visible': True}
        hp_unknown = {'address': 0x403, 'owner_slot': 0x403, 'kind': 'container', 'name': 'hpUnknown', 'own_visible': True}

        cls_map = {
            0x401: 'components::Hardpoint',
            0x402: 'components::Hardpoint',
            0x403: 'components::Hardpoint',
        }
        refs = {
            (0x300, '_arc'): {'as3': 0x400, 'display': 0x400, 'owner_slot': 0x400, 'own_visible': True},
        }
        fields = {
            (0x300, '_analysisMode'): True,
            (0x300, '_showFiregroupWarning'): True,
            (0x401, '_activeSide'): 0,
            (0x401, '_currentStatus'): 0,
            (0x401, '_blockedByUIMode'): True,
            (0x402, '_activeSide'): 1,
            (0x402, '_currentStatus'): 5,  # STATUS_OUTOFAMMO
            (0x402, '_blockedByUIMode'): False,
            (0x403, '_activeSide'): 1,
            (0x403, '_currentStatus'): 0,
            # 0x403 intentionally omits _blockedByUIMode -> falls back to root_firegroup_warning (True).
        }
        strings = {
            (0x402, '_currentStatusStr'): 'OUT OF AMMO',
        }
        texts = {
            (0x401, 'nameWrapper'): '2F Pulse Laser',
            (0x402, 'nameWrapper'): '2G Multi-cannon',
            (0x403, 'nameWrapper'): '1D Beam Laser',
        }

        fake_graph = Mock()
        fake_graph.nodes = {0x400: arc_node}
        fake_graph.menu = Mock()
        fake_graph.menu.children.side_effect = lambda node: (
            [hp_blocked, hp_unblocked, hp_unknown] if node['address'] == 0x400 else ()
        )
        fake_graph.from_display.side_effect = lambda addr, _slot: {'as3': addr, 'own_visible': True}

        with patch('native.hubs.scaleform.memory._cached_class_name', side_effect=lambda _g, obj, _c: cls_map.get(obj['as3'], '')), \
             patch('native.hubs.scaleform.hud.combat._cached_class_name', side_effect=lambda _g, obj, _c: cls_map.get(obj['as3'], '')), \
             patch('native.hubs.scaleform.hud.combat._read_reference_fast', side_effect=lambda _g, obj, fld, _c, **_kw: refs.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._read_field_fast', side_effect=lambda _g, obj, fld, _k, _c: fields.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._read_string_field_fast', side_effect=lambda _g, obj, fld, _c: strings.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._read_text_ref', side_effect=lambda _g, obj, fld, _c: texts.get((obj['as3'], fld))):
            hardpoints, utilities, analysis_mode, fg_warn, _lhs, _rhs = _read_cockpit_hud_ring(
                fake_graph, {'as3': 0x300, 'own_visible': True}, None,
            )

        self.assertTrue(analysis_mode)
        self.assertTrue(fg_warn)
        self.assertEqual(utilities, [])
        self.assertEqual(len(hardpoints), 3)
        by_name = {hp.name: hp for hp in hardpoints}
        self.assertTrue(by_name['2F Pulse Laser'].blocked_by_ui_mode)
        self.assertFalse(by_name['2G Multi-cannon'].blocked_by_ui_mode)
        self.assertEqual(by_name['2G Multi-cannon'].status_name, 'STATUS_OUTOFAMMO')
        self.assertEqual(by_name['2G Multi-cannon'].status_text, 'OUT OF AMMO')
        self.assertTrue(by_name['1D Beam Laser'].blocked_by_ui_mode)

    def test_system_map_cursor_strips_html_tags_and_unresolved_localization_tokens(self):
        from unittest.mock import Mock, patch
        from elite_access.i18n import use_language
        from native.hubs.scaleform.focus_format import _clean_text_token
        from native.hubs.scaleform.screens.map_ui import (
            _read_galaxy_map_item_details,
            _read_map_selection_fallback,
        )

        # Direct unit checks on Scaleform HTML markup + unresolved $Token; placeholders (Issue #28).
        raw_leak = "<font color = '#FFFFFF'>$Galaxy_Map_Hold_Shortcut;<font color='#FF6F00'> $SystemMap_Target;"
        self.assertIsNone(_clean_text_token(raw_leak))
        self.assertEqual(
            _clean_text_token("<font color='#FF6F00'>Hold</font> to target <font color='#FFFFFF'>Dromi</font>"),
            'Hold to target Dromi',
        )
        self.assertEqual(
            _clean_text_token("<font color='#FFFFFF'>Dromi</font> <font color='#FF6F00'>$SystemMap_Target;</font>"),
            'Dromi',
        )
        self.assertEqual(_clean_text_token('< 10 Ls'), '< 10 Ls')
        primary, desc = _order_and_clean_texts([
            ('label', 'Dromi'),
            ('tooltip', raw_leak),
            ('sub', "<b>Main Star</b><br>Class G"),
        ])
        self.assertEqual(primary, ('Dromi', 'Main Star Class G'))
        self.assertIsNone(desc)

        # End-to-end _read_galaxy_map_item_details + _read_map_selection_fallback + format_ui_focus in KO and EN.
        focused_det = {'as3': 0x421, 'display': 0x421, 'own_visible': True}
        item_ui = {'as3': 0x420, 'display': 0x420, 'own_visible': True}
        content_node = {'address': 0x100, 'owner_slot': 0x101, 'kind': 'container', 'name': 'content', 'own_visible': True}
        fake_graph = Mock()
        fake_graph.nodes = {}
        fake_graph.from_display.return_value = {'as3': 0x100, 'own_visible': True}

        strings = {
            (0x421, '_label'): 'Dromi',
            (0x421, '_tooltipLabel'): raw_leak,
        }
        fields = {
            (0x421, '_desiredVisiblity'): True,
            (0x421, '_progressAmount'): 0.0,
        }
        with patch('native.hubs.scaleform.screens.map_ui._read_reference_fast', side_effect=lambda _g, obj, fld, _c, **_kw: focused_det if (obj['as3'], fld) == (0x420, 'focusedItemDetails') else None), \
             patch('native.hubs.scaleform.screens.map_ui._read_field_fast', side_effect=lambda _g, obj, fld, _k, _c: fields.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.screens.map_ui._read_string_field_fast', side_effect=lambda _g, obj, fld, _c: strings.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.screens.map_ui._read_map_route_summary', return_value=()):
            det = _read_galaxy_map_item_details(fake_graph, item_ui, 'focusedItemDetails', None)
            self.assertEqual(det, {'label': 'Dromi', 'tooltip': None, 'holding_active': False})

            for lang, expected_screen, expected_section in (
                ('ko', '성계 지도', '지도 커서'),
                ('en', 'System Map', 'Map cursor'),
            ):
                with self.subTest(lang=lang), use_language(lang):
                    fb = _read_map_selection_fallback(
                        fake_graph, content_node, None,
                        is_system_map=True, labels_overlay={'focused': det, 'selected': None, 'current': None},
                    )
                    self.assertEqual(fb, ('map_cursor', expected_section, ('Dromi',), None))
                    snap = UIFocusSnapshot(
                        screen_kind='map_ui', root_class='MapUIApp', screen_label=expected_screen,
                        section_name=fb[0], section_label=fb[1], popup_label=None,
                        control_name='map_selection', control_class='MapUIApp', texts=fb[2], gui_focus=7,
                    )
                    spoken = format_ui_focus(snap)
                    self.assertEqual(spoken, f'{expected_screen}, {expected_section}, Dromi')
                    self.assertNotIn('<font', spoken)
                    self.assertNotIn('$Galaxy_Map_Hold_Shortcut;', spoken)
                    self.assertNotIn('$SystemMap_Target;', spoken)

    def test_combat_hud_skips_builtin_flash_traits_and_propagates_anchor_change(self):
        from unittest.mock import Mock, patch
        from native.collector.packet_session import PacketAnchorChanged
        from native.hubs.scaleform.hud.combat import (
            _read_cockpit_hud_ring,
            _read_target_sights,
        )

        arc_node = {'address': 0x400, 'owner_slot': 0x400, 'kind': 'container', 'name': '_arc', 'own_visible': True}
        arc_sprite = {'address': 0x401, 'owner_slot': 0x401, 'kind': 'container', 'name': 'bg', 'own_visible': True}
        hp_node = {'address': 0x402, 'owner_slot': 0x402, 'kind': 'container', 'name': 'hp1', 'own_visible': True}
        util_node = {'address': 0x410, 'owner_slot': 0x410, 'kind': 'container', 'name': '_utilityContainer', 'own_visible': True}
        util_sprite = {'address': 0x411, 'owner_slot': 0x411, 'kind': 'container', 'name': 'decor', 'own_visible': True}
        uhp_node = {'address': 0x412, 'owner_slot': 0x412, 'kind': 'container', 'name': 'uhp1', 'own_visible': True}

        med_node = {'address': 0x500, 'owner_slot': 0x500, 'kind': 'container', 'name': '_mediumIndicators', 'own_visible': True}
        med_sprite = {'address': 0x501, 'owner_slot': 0x501, 'kind': 'container', 'name': 'mask', 'own_visible': True}
        msl_node = {'address': 0x502, 'owner_slot': 0x502, 'kind': 'container', 'name': 'msl', 'own_visible': True}
        sml_node = {'address': 0x510, 'owner_slot': 0x510, 'kind': 'container', 'name': '_smallIndicators', 'own_visible': True}
        lead_node = {'address': 0x511, 'owner_slot': 0x511, 'kind': 'container', 'name': 'lead', 'own_visible': True}

        children_map = {
            0x400: [arc_sprite, hp_node],
            0x410: [util_sprite, uhp_node],
            0x500: [med_sprite, msl_node],
            0x510: [lead_node],
        }
        builtin_addrs = {0x401, 0x411, 0x501, 0x602}
        cls_map = {
            0x402: 'components::Hardpoint',
            0x412: 'components::UtilityHardpoint',
            0x502: 'components::MissileGunsight',
            0x511: 'components::LeadingSight',
        }
        refs = {
            (0x300, '_arc'): {'as3': 0x400, 'display': 0x400, 'owner_slot': 0x400, 'own_visible': True},
            (0x300, '_utilityContainer'): {'as3': 0x410, 'display': 0x410, 'owner_slot': 0x410, 'own_visible': True},
            (0x310, '_mediumIndicators'): {'as3': 0x500, 'display': 0x500, 'owner_slot': 0x500, 'own_visible': True},
            (0x310, '_smallIndicators'): {'as3': 0x510, 'display': 0x510, 'owner_slot': 0x510, 'own_visible': True},
            (0x502, 'locked'): {'as3': 0x604, 'own_visible': True},
            (0x502, '_current'): {'as3': 0x602, 'own_visible': True},
        }
        fields = {
            (0x402, '_activeSide'): 1,
            (0x402, '_currentStatus'): 3,
            (0x412, 'components:UtilityItem::_activeSide'): 0,
            (0x412, 'components:UtilityItem::_currentStatus'): 3,
            (0x502, '_state'): 23,
        }
        texts = {
            (0x402, '_rhsNameWrapper'): 'Multi-Cannon',
            (0x412, '_lhsNameWrapper'): 'Chaff Launcher',
        }

        fake_graph = Mock()
        fake_graph.nodes = {0x400: arc_node, 0x410: util_node, 0x500: med_node, 0x510: sml_node}
        fake_graph.menu = Mock()
        fake_graph.menu.children.side_effect = lambda node: children_map.get(node['address'], ())
        fake_graph.from_display.side_effect = lambda addr, _slot: {'as3': addr, 'own_visible': True}

        def fake_cls(_g, obj, _c):
            addr = obj['as3']
            if addr in builtin_addrs:
                raise ValueError('classname_traits_type_unverified')
            return cls_map.get(addr, '')

        with patch('native.hubs.scaleform.memory._cached_class_name', side_effect=fake_cls), \
             patch('native.hubs.scaleform.hud.combat._cached_class_name', side_effect=fake_cls), \
             patch('native.hubs.scaleform.hud.combat._read_reference_fast', side_effect=lambda _g, obj, fld, _c, **_kw: refs.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._read_field_fast', side_effect=lambda _g, obj, fld, _k, _c: fields.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._read_string_field_fast', return_value=None), \
             patch('native.hubs.scaleform.hud.combat._read_text_ref', side_effect=lambda _g, obj, fld, _c: texts.get((obj['as3'], fld))):
            hardpoints, utilities, _am, _warn, _lhs, _rhs = _read_cockpit_hud_ring(
                fake_graph, {'as3': 0x300, 'own_visible': True}, None,
            )
            sights = _read_target_sights(fake_graph, {'as3': 0x310, 'own_visible': True}, None)

        self.assertEqual(len(hardpoints), 1)
        self.assertEqual(hardpoints[0].name, 'Multi-Cannon')
        self.assertEqual(hardpoints[0].side, 'right')
        self.assertEqual(len(utilities), 1)
        self.assertEqual(utilities[0].name, 'Chaff Launcher')
        self.assertTrue(sights.leading_sight_visible)
        self.assertTrue(sights.missile_locked)
        self.assertEqual(sights.gunsight_state, 23)

        def raise_anchor(_g, obj, _c):
            if obj['as3'] == 0x401 or obj['as3'] == 0x501:
                raise PacketAnchorChanged('anchor_moved')
            return ''

        with patch('native.hubs.scaleform.memory._cached_class_name', side_effect=raise_anchor), \
             patch('native.hubs.scaleform.hud.combat._cached_class_name', side_effect=raise_anchor), \
             patch('native.hubs.scaleform.hud.combat._read_reference_fast', side_effect=lambda _g, obj, fld, _c, **_kw: refs.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._read_field_fast', return_value=None), \
             patch('native.hubs.scaleform.hud.combat._read_text_ref', return_value=None):
            with self.assertRaises(PacketAnchorChanged):
                _read_cockpit_hud_ring(fake_graph, {'as3': 0x300, 'own_visible': True}, None)
            with self.assertRaises(PacketAnchorChanged):
                _read_target_sights(fake_graph, {'as3': 0x310, 'own_visible': True}, None)

    def test_combat_hud_skips_uninitialised_utility_pool_and_formats_radar_compass(self):
        from unittest.mock import Mock, patch
        from elite_access.i18n import use_language
        from native.hubs.scaleform.models import CompassSnapshot
        from native.hubs.scaleform.hud.compass_math import format_compass_direction
        from native.hubs.scaleform.hud.combat import _read_cockpit_hud_ring

        util_node = {'address': 0x410, 'owner_slot': 0x410, 'kind': 'container', 'name': '_utilityContainer', 'own_visible': True}
        pooled_uninit = {'address': 0x411, 'owner_slot': 0x411, 'kind': 'container', 'name': 'u0', 'own_visible': True}
        active_util = {'address': 0x412, 'owner_slot': 0x412, 'kind': 'container', 'name': 'u1', 'own_visible': True}

        refs = {
            (0x300, '_utilityContainer'): {'as3': 0x410, 'display': 0x410, 'owner_slot': 0x410, 'own_visible': True},
            (0x411, 'lhs'): {'as3': 0x421, 'own_visible': True},
            (0x412, 'lhs'): {'as3': 0x422, 'own_visible': True},
        }
        fields = {
            (0x411, '_activeSide'): 5,
            (0x411, '_currentStatus'): 0,
            (0x411, '_initialised'): False,
            (0x412, '_activeSide'): 0,
            (0x412, '_currentStatus'): 3,
            (0x412, '_initialised'): True,
        }
        texts = {
            (0x411, '_lhsNameWrapper'): 'Phantom Scanner',
            (0x412, '_lhsNameWrapper'): 'Chaff Launcher',
        }
        fake_graph = Mock()
        fake_graph.nodes = {0x410: util_node}
        fake_graph.menu = Mock()
        fake_graph.menu.children.side_effect = lambda node: [pooled_uninit, active_util] if node['address'] == 0x410 else ()
        fake_graph.from_display.side_effect = lambda addr, _slot: {'as3': addr, 'own_visible': True}

        with patch('native.hubs.scaleform.memory._cached_class_name', return_value='components::UtilityHardpoint'), \
             patch('native.hubs.scaleform.hud.combat._cached_class_name', return_value='components::UtilityHardpoint'), \
             patch('native.hubs.scaleform.hud.combat._read_reference_fast', side_effect=lambda _g, obj, fld, _c, **_kw: refs.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._read_field_fast', side_effect=lambda _g, obj, fld, _k, _c: fields.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.combat._read_string_field_fast', return_value=None), \
             patch('native.hubs.scaleform.hud.combat._read_text_ref', side_effect=lambda _g, obj, fld, _c: texts.get((obj['as3'], fld))):
            _hps, utils, _am, _warn, _lhs, _rhs = _read_cockpit_hud_ring(
                fake_graph, {'as3': 0x300, 'own_visible': True}, None,
            )

        self.assertEqual([u.name for u in utils], ['Chaff Launcher'])

        rad_target = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, raw_x=100, raw_y=200,
            vector=(0.1, 0.96, 0.25), azimuth_deg=6.0, elevation_deg=14.5, off_axis_deg=15.7,
            aligned=False, validated=True, source='radar_target',
            target_name='Solar Fluke', target_distance='5.42km',
        )
        rad_contact = CompassSnapshot(
            active=True, in_front=False, prev_dir=3, raw_x=0, raw_y=200,
            vector=(0.0, -0.95, 0.31), azimuth_deg=180.0, elevation_deg=18.0, off_axis_deg=162.0,
            aligned=False, validated=True, source='radar_contact',
            target_name='Unlocked armed ship',
        )
        with use_language('ko'):
            ko_t = format_compass_direction(rad_target)
            ko_c = format_compass_direction(rad_contact)
            self.assertIn('Solar Fluke', ko_t)
            self.assertIn('5.42km', ko_t)
            self.assertIn('오른쪽 6도', ko_t)
            self.assertIn('G 또는 T로 잠금', ko_c)
        with use_language('en'):
            en_t = format_compass_direction(rad_target)
            en_c = format_compass_direction(rad_contact)
            self.assertIn('Solar Fluke', en_t)
            self.assertIn('5.42km', en_t)
            self.assertIn('right 6 degrees', en_t)
            self.assertIn('press G or T to lock', en_c)

    def test_direct_info_res_chain_manager_none_and_unseeded_overlay_scan(self):
        from unittest.mock import Mock, patch
        from native.hubs.scaleform.constants import BUILD_ID
        from native.collector.packet_session import Limits
        from native.collector.packet_session import WatchReads
        from native.hubs.scaleform.hud.ship_computer import read_ship_computer_hud
        from native.hubs.scaleform.models import UISessionCache
        from native.hubs.scaleform.resources import _read_resource_chain_fast
        from native.tests.fixtures_scaleform import RegisteredOptionsMemory

        # 1. Real byte-fixture _read_resource_chain_fast(..., manager=None) must NOT crash on hex(None).
        rom = RegisteredOptionsMemory()
        orig_rom_read = rom.read
        game = {'pid': 1234, 'creation': 134000000000000000, 'path': r'C:\Games\EliteDangerous64.exe'}

        class _RealRomSession:
            module_base = rom.module_base
            build_id = BUILD_ID
            supports_read_batch = True
            supports_fast_packet = True
            max_read_batch_items = 64
            max_read_batch_bytes = 32768
            max_read_batch_line_chars = 3960
            command_id = 0
            closed = False
            connection_failed = False

            def __init__(self):
                self.game = dict(game)
                self.packet_id = None

            def begin(self, *_args, **_kwargs):
                self.packet_id = 1

            def end_retry(self):
                self.packet_id = None
                return {'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 1.0}

            def discard(self):
                self.packet_id = None

            def read(self, *req):
                return orig_rom_read(*req)

            def read_batch(self, reqs):
                return tuple(orig_rom_read(*req) for req in reqs)

        io_rom = WatchReads(_RealRomSession(), Limits(max_requests=2000, max_seconds=5.0), emit=None)
        chain_none = _read_resource_chain_fast(
            io_rom, rom.module_base, rom.resource, rom.button_nodes[0] + 16, None,
        )
        self.assertIsNone(chain_none['manager'])
        self.assertEqual(int(chain_none['root'], 0), rom.root)
        self.assertEqual(int(chain_none['root_owner_slot'], 0), rom.stage + 0x110)

        # 2. read_ship_computer_hud(..., direct_info_res=...) exercises the real non-mocked
        #    _read_resource_chain_fast(..., manager=None) 1-hop path AND scans comps[1] for
        #    HeadlockedTextApp whenever cache.info_component_index is unseeded, then narrows
        #    to order[:1] only once cache.info_component_index is verified.
        overlay_rom = RegisteredOptionsMemory()
        direct_res = (rom.resource, rom.button_nodes[0] + 16)
        overlay_root_addr = rom.root + 0x10000
        overlay_res_addr = rom.resource + 0x20000
        overlay_node_addr = rom.button_nodes[0] + 0x20000

        def _fake_from_display(self_graph, addr, slot):
            if addr == rom.root:
                self_graph.nodes[addr] = {'address': addr, 'owner_slot': slot, 'own_visible': True, 'kind': 'container'}
                return {'as3': 0xA001, 'display': addr, 'owner_slot': slot, 'own_visible': True}
            if addr == overlay_root_addr:
                self_graph.nodes[addr] = {'address': addr, 'owner_slot': slot, 'own_visible': True, 'kind': 'container'}
                return {'as3': 0xB001, 'display': addr, 'owner_slot': slot, 'own_visible': True}
            raise ValueError(f'unexpected display addr {hex(addr)}')

        def _fake_cls(_g, obj, _c):
            return {0xA001: 'CockpitInfoPanelApp', 0xB001: 'HeadlockedTextApp'}.get(obj['as3'], 'OtherApp')

        def _fake_ref(_g, obj, fld, _c, **_kw):
            return {
                (0xA001, 'content'): {'as3': 0xA002, 'own_visible': True},
                (0xB001, 'content'): {'as3': 0xB002, 'own_visible': True},
                (0xB002, 'displayBox'): {'as3': 0xB003, 'own_visible': True},
                (0xB003, 'interior'): {'as3': 0xB004, 'own_visible': True},
            }.get((obj['as3'], fld))

        def _fake_text(_g, obj, fld, _c):
            return {
                (0xA002, 'genericMessage'): 'FRAME SHIFT DRIVE CHARGING',
                (0xB004, 'textField'): 'ALIGN WITH ESCAPE VECTOR',
            }.get((obj['as3'], fld))

        # 2a. skip_overlay_scan=True: 1-hop direct_info_res succeeds without touching scheduler!
        sched_mock = Mock(side_effect=AssertionError('scheduler should not be scanned when direct_info_res succeeds with skip_overlay_scan=True'))
        with patch('native.hubs.scaleform.hud.ship_computer.read_ui_scheduler_components', sched_mock), \
             patch('native.hubs.scaleform.discovery_packet.DiscoveryPacket.from_display', _fake_from_display), \
             patch('native.hubs.scaleform.hud.ship_computer._cached_class_name', side_effect=_fake_cls), \
             patch('native.hubs.scaleform.hud.ship_computer._read_reference_fast', side_effect=_fake_ref), \
             patch('native.hubs.scaleform.hud.ship_computer._read_field_fast', return_value=0), \
             patch('native.hubs.scaleform.hud.ship_computer._read_text_ref', side_effect=_fake_text):
            snap_fast = read_ship_computer_hud(
                _RealRomSession(),
                game=game,
                cache=UISessionCache(rom.module_base),
                direct_info_res=direct_res,
                skip_overlay_scan=True,
            )
        self.assertIsNotNone(snap_fast)
        assert snap_fast is not None
        self.assertEqual(snap_fast.generic_message, 'FRAME SHIFT DRIVE CHARGING')
        self.assertEqual(sched_mock.call_count, 0)

        # 2b. skip_overlay_scan=False with unseeded cache.info_component_index=None:
        #     direct_info_res uses real _read_resource_chain_fast(manager=None), AND comps[1]
        #     HeadlockedTextApp MUST still be scanned (not dropped by order[:1]).
        visited_comps: list[int] = []
        fake_comps = [{'comp_id': 0}, {'comp_id': 1}]

        def _fake_reg_resources(_io, _mb, comp):
            cid = comp['comp_id']
            visited_comps.append(cid)
            if cid == 0:
                return {'settled': True, 'manager': hex(rom.manager), 'resources': []}
            return {
                'settled': True,
                'manager': hex(rom.manager),
                'resources': [{'resource': hex(overlay_res_addr), 'node': hex(overlay_node_addr)}],
            }

        real_chain_fn = _read_resource_chain_fast

        def _chain_dispatch(io_arg, mb_arg, res_arg, slot_arg, mgr_arg):
            if res_arg == rom.resource:
                return real_chain_fn(io_arg, mb_arg, res_arg, slot_arg, mgr_arg)
            if res_arg == overlay_res_addr:
                return {
                    'resource': hex(overlay_res_addr),
                    'resource_owner_slot': hex(slot_arg),
                    'manager': hex(mgr_arg) if mgr_arg is not None else None,
                    'holder': hex(overlay_rom.holder),
                    'root': hex(overlay_root_addr),
                    'root_owner_slot': hex(overlay_root_addr + 0x10),
                }
            raise ValueError('unexpected resource')

        cache_unseeded = UISessionCache(rom.module_base)
        with patch('native.hubs.scaleform.hud.ship_computer.read_ui_scheduler_components', return_value={'components': fake_comps}), \
             patch('native.hubs.scaleform.hud.ship_computer._read_registered_resources_fast', side_effect=_fake_reg_resources), \
             patch('native.hubs.scaleform.hud.ship_computer._read_resource_chain_fast', side_effect=_chain_dispatch), \
             patch('native.hubs.scaleform.discovery_packet.DiscoveryPacket.from_display', _fake_from_display), \
             patch('native.hubs.scaleform.hud.ship_computer._cached_class_name', side_effect=_fake_cls), \
             patch('native.hubs.scaleform.hud.ship_computer._read_reference_fast', side_effect=_fake_ref), \
             patch('native.hubs.scaleform.hud.ship_computer._read_field_fast', return_value=0), \
             patch('native.hubs.scaleform.hud.ship_computer._read_text_ref', side_effect=_fake_text):
            snap_unseeded = read_ship_computer_hud(
                _RealRomSession(),
                game=game,
                cache=cache_unseeded,
                direct_info_res=direct_res,
                skip_overlay_scan=False,
            )
            self.assertIsNotNone(snap_unseeded)
            assert snap_unseeded is not None
            self.assertEqual(snap_unseeded.generic_message, 'FRAME SHIFT DRIVE CHARGING')
            self.assertEqual(snap_unseeded.headlocked_text, 'ALIGN WITH ESCAPE VECTOR')
            self.assertEqual(visited_comps, [0, 1])

            # 2c. Once cache.info_component_index IS verified (1), order narrows to [1] only.
            visited_comps.clear()
            cache_unseeded.info_component_index = 1
            snap_seeded = read_ship_computer_hud(
                _RealRomSession(),
                game=game,
                cache=cache_unseeded,
                direct_info_res=direct_res,
                skip_overlay_scan=False,
            )
            self.assertIsNotNone(snap_seeded)
            assert snap_seeded is not None
            self.assertEqual(snap_seeded.headlocked_text, 'ALIGN WITH ESCAPE VECTOR')
            self.assertEqual(visited_comps, [1])


    def test_h1_root_select_station_active_root_fast_and_map_ui_preskip(self):
        import struct
        from types import SimpleNamespace
        from unittest.mock import patch
        from native.hubs.scaleform.root_select import _select_active_root

        module_base = 0x140000000
        holders = {
            0x1000: 0xA100,
            0x2000: 0xA200,
            0x3000: 0xA300,
            0x4000: 0xA400,
            0x5000: 0xA500,
            0x6000: 0xA600,
            0x7000: 0xA700,
        }
        res_info = {
            0x1000: ('Outfitting3App', True, False),
            0x2000: ('MissionBoardApp', False, False),
            0x3000: ('CodexApp', True, False),
            0x4000: ('MainMenuApp', False, False),
            0x5000: ('MapUIApp', True, False),
            0x6000: ('BasicMenuApp', True, False),
            0x7000: ('StationMenu2App', True, False),
        }
        active_ids: list[int] = []
        probed: list[int] = []

        class _BatchIO:
            phase = 'discovery'
            module_read = None
            session = SimpleNamespace(supports_read_batch=True)

            def read(self, addr, size, slot, owner, span):
                if addr == owner + 0x3a8 and size == 8:
                    return struct.pack('<Q', holders[owner])
                raise AssertionError(f'unexpected read {hex(addr)} owner={hex(owner)}')

            def read_many(self, keys):
                return tuple(self.read(*k) for k in keys)

        def _fake_registry(*_a, **_k):
            return {
                'group_count': 1,
                'groups': [{'row_address': '0x9000'}],
                'records': [{
                    'record': '0x9100',
                    'record_owner_slot': '0x9008',
                    'vectors': {
                        'pending': {'capacity': 4, 'count': 0, 'address': '0x9200'},
                        'dispatch': {'capacity': 4, 'count': 0, 'address': '0x9300'},
                    },
                }],
                'components': [{'manager': '0x50000', 'manager_owner_slot': '0x50010', 'component': '0x50100'}],
            }

        def _fake_resources(io_arg, _base, _comp):
            io_arg._button_group_meta = {
                0x50000: {
                    'manager': 0x50000, 'manager_slot': 0x50010, 'component': 0x50100,
                    'first': 0x60000, 'last': 0x60000, 'stored_target_count': len(active_ids),
                    'list_nodes': (), 'list_node_tmasks': (),
                },
            }
            return {
                'manager': '0x50000',
                'settled': True,
                'resources': [
                    {'resource': hex(r), 'node': hex(0x60000 + i * 0x20), 'target_mask_set': True}
                    for i, r in enumerate(active_ids)
                ],
            }

        def _fake_chain(_io, _base, res, slot, mgr):
            probed.append(res)
            return {
                'resource': hex(res),
                'resource_owner_slot': hex(slot),
                'manager': hex(mgr),
                'holder': hex(holders[res]),
                'movie': hex(res + 0x10),
                'script_root': hex(res + 0x20),
                'stage': hex(res + 0x30),
                'root': hex(res + 0x100),
                'root_owner_slot': hex(res + 0x110),
            }

        class _FakeDP:
            def __init__(self, _io, _base):
                self.nodes = {}

            def from_display(self, root_addr, slot):
                res = root_addr - 0x100
                cls, is_open, is_closing = res_info[res]
                self.nodes[root_addr] = {'address': root_addr, 'owner_slot': slot, 'bridge_index': 0, 'own_visible': True}
                return {
                    'as3': res + 0x200, 'traits': res, 'owner_slot': slot, 'display': root_addr,
                    'instance_vtable_rva': 0x1234, 'own_visible': True, 'class': cls,
                    'values': {'isOpen': is_open, 'isClosing': is_closing},
                }

            def class_name(self, item):
                return item['class']

            def value(self, item, name, _kind):
                return item['values'][name]

        def _fake_slot_off(_g, _item, name, _kind, _c):
            return 0x40 if name == 'isOpen' else (0x41 if name == 'isClosing' else None)

        io = _BatchIO()
        with patch('native.hubs.scaleform.root_select.read_ui_scheduler_components', side_effect=_fake_registry), \
             patch('native.hubs.scaleform.root_select._read_registered_resources_fast', side_effect=_fake_resources), \
             patch('native.hubs.scaleform.root_select._read_resource_chain_fast', side_effect=_fake_chain), \
             patch('native.hubs.scaleform.root_select.DiscoveryPacket', _FakeDP), \
             patch('native.hubs.scaleform.root_select._resolve_slot_offset', side_effect=_fake_slot_off):
            # 1. gui_focus=5: Outfitting3App (prio 2 station_service) with peer MissionBoardApp,
            #    cached CodexApp, cached MapUIApp, and closed MainMenuApp -> active_root_fast is cached.
            active_ids[:] = [0x1000, 0x2000, 0x3000, 0x4000, 0x5000]
            cache = UISessionCache(module_base)
            cache.last_active_root_class = 'Outfitting3App'
            for r in active_ids:
                cache.set_resource_class(r, res_info[r][0], r + 0x100, holder_addr=holders[r])
            probed.clear()
            chosen = _select_active_root(io, module_base, gui_focus=5, cache=cache)
            self.assertIsNotNone(chosen)
            self.assertEqual(chosen[1], 'Outfitting3App')
            self.assertEqual(probed, [0x4000, 0x1000])
            self.assertIsNotNone(cache.active_root_fast)
            self.assertEqual(
                [hc['resource'] for hc in cache.active_root_fast['higher_prio_checks']],
                [0x4000],
            )

            # 2. gui_focus=5 with cold/unseen open CodexApp + StationMenu2App (prio 3):
            #    CodexApp is ignored on post-chain filter and active_root_fast still caches StationMenu2App.
            active_ids[:] = [0x3000, 0x7000]
            cache_cold = UISessionCache(module_base)
            probed.clear()
            chosen_cold = _select_active_root(io, module_base, gui_focus=5, cache=cache_cold)
            self.assertIsNotNone(chosen_cold)
            self.assertEqual(chosen_cold[1], 'StationMenu2App')
            self.assertIsNotNone(cache_cold.active_root_fast)
            self.assertEqual(cache_cold.active_root_fast['higher_prio_checks'], ())

            # 3. gui_focus=5 with open BasicMenuApp (prio 2, kind='menu') alongside Outfitting3App:
            #    BasicMenuApp must NOT be skipped by early-return and must win the tie-breaker.
            active_ids[:] = [0x1000, 0x6000]
            cache_menu = UISessionCache(module_base)
            cache_menu.last_active_root_class = 'Outfitting3App'
            for r in active_ids:
                cache_menu.set_resource_class(r, res_info[r][0], r + 0x100, holder_addr=holders[r])
            probed.clear()
            chosen_menu = _select_active_root(io, module_base, gui_focus=5, cache=cache_menu)
            self.assertIsNotNone(chosen_menu)
            self.assertEqual(chosen_menu[1], 'BasicMenuApp')
            self.assertIn(0x6000, probed)

            # 4. Cached MapUIApp pre-skipped at gui_focus=0 and 9, probed at 6 and None.
            active_ids[:] = [0x5000]
            for gf, expect_probed in ((0, False), (9, False), (6, True), (None, True)):
                with self.subTest(gui_focus=gf):
                    cache_map = UISessionCache(module_base)
                    cache_map.set_resource_class(0x5000, 'MapUIApp', 0x5100, holder_addr=holders[0x5000])
                    probed.clear()
                    _select_active_root(io, module_base, gui_focus=gf, cache=cache_map)
                    self.assertEqual(0x5000 in probed, expect_probed)

    def test_h2_read_ref_or_child_text_short_circuits_resolved_hidden_and_empty_refs(self):
        from unittest.mock import Mock, patch
        from native.hubs.scaleform import dom as sf_dom

        owner_obj = {'as3': 0x100, 'traits': 0x200, 'owner_slot': 0x108}
        owner_node = {'address': 0x1000, 'owner_slot': 0x1008, 'kind': 'container', 'own_visible': True}
        fallback_child = {'address': 0x2000, 'owner_slot': 0x2008, 'kind': 'text', 'name': 'title', 'own_visible': True}

        def _make_graph(nodes, text_map, *, fail_node=False, children_map=None):
            g = Mock()
            g.nodes = dict(nodes)
            g.menu = Mock()
            g.menu.text.side_effect = lambda n: text_map.get(n['address'], '')
            g.menu.children.side_effect = lambda n: (children_map or {}).get(n['address'], ())
            if fail_node:
                g.menu.node.side_effect = ValueError('missing_node')
            return g

        # 1. Hidden ref (own_visible=False) -> no BFS.
        g_hid = _make_graph({}, {0x2000: 'Fallback'})
        with patch.object(sf_dom._mem, '_read_reference_fast', return_value={'as3': 0x10, 'own_visible': False}), \
             patch.object(sf_dom, '_find_visible_child', return_value=fallback_child) as bfs:
            self.assertIsNone(sf_dom._read_ref_or_child_text(g_hid, owner_obj, owner_node, 'title', None))
            self.assertEqual(bfs.call_count, 0)

        # 2. Resolved hidden display node -> no BFS.
        g_nhid = _make_graph({0x30: {'address': 0x30, 'kind': 'text', 'own_visible': False}}, {0x2000: 'Fallback'})
        with patch.object(sf_dom._mem, '_read_reference_fast', return_value={'as3': 0x10, 'display': 0x30}), \
             patch.object(sf_dom, '_find_visible_child', return_value=fallback_child) as bfs:
            self.assertIsNone(sf_dom._read_ref_or_child_text(g_nhid, owner_obj, owner_node, 'title', None))
            self.assertEqual(bfs.call_count, 0)

        # 3. Resolved empty text display node -> no BFS.
        g_empty_txt = _make_graph({0x31: {'address': 0x31, 'kind': 'text', 'own_visible': True}}, {0x31: '', 0x2000: 'Fallback'})
        with patch.object(sf_dom._mem, '_read_reference_fast', return_value={'as3': 0x10, 'display': 0x31, 'own_visible': True}), \
             patch.object(sf_dom, '_find_visible_child', return_value=fallback_child) as bfs:
            self.assertIsNone(sf_dom._read_ref_or_child_text(g_empty_txt, owner_obj, owner_node, 'title', None))
            self.assertEqual(bfs.call_count, 0)
            self.assertIsNone(sf_dom._read_text_ref(g_empty_txt, owner_obj, 'title', None))

        # 4. Resolved empty container display node -> no BFS.
        g_empty_cont = _make_graph({0x32: {'address': 0x32, 'kind': 'container', 'own_visible': True}}, {0x2000: 'Fallback'})
        with patch.object(sf_dom._mem, '_read_reference_fast', return_value={'as3': 0x10, 'display': 0x32, 'own_visible': True}), \
             patch.object(sf_dom, '_find_visible_child', return_value=fallback_child) as bfs:
            self.assertIsNone(sf_dom._read_ref_or_child_text(g_empty_cont, owner_obj, owner_node, 'title', None))
            self.assertEqual(bfs.call_count, 0)

        # 5. Missing/null ref -> falls back to BFS.
        g_null = _make_graph({}, {0x2000: 'Fallback'})
        with patch.object(sf_dom._mem, '_read_reference_fast', return_value=None), \
             patch.object(sf_dom, '_find_visible_child', return_value=fallback_child) as bfs:
            self.assertEqual(sf_dom._read_ref_or_child_text(g_null, owner_obj, owner_node, 'title', None), 'Fallback')
            self.assertEqual(bfs.call_count, 1)

        # 6. Ref with unresolved display in minimal synthetic fixture -> falls back to BFS.
        g_unres = _make_graph({}, {0x2000: 'Fallback'}, fail_node=True)
        with patch.object(sf_dom._mem, '_read_reference_fast', return_value={'as3': 0x10, 'display': 0x999, 'owner_slot': 0x18}), \
             patch.object(sf_dom, '_find_visible_child', return_value=fallback_child) as bfs:
            self.assertEqual(sf_dom._read_ref_or_child_text(g_unres, owner_obj, owner_node, 'title', None), 'Fallback')
            self.assertEqual(bfs.call_count, 1)

        # 7. _read_text_ref still returns plain str | None when populated.
        g_ok = _make_graph({}, {})
        with patch.object(sf_dom._mem, '_read_reference_fast', return_value={'as3': 0x10, 'text': 'Shields', 'own_visible': True}):
            self.assertEqual(sf_dom._read_text_ref(g_ok, owner_obj, 'title', None), 'Shields')

    def test_h19_hud_batch_holder_precheck_skips_matching_and_probes_changed(self):
        import struct
        from unittest.mock import patch
        from native.hubs.scaleform.constants import BUILD_ID
        from native.hubs.scaleform.hud.compass import read_compass_state
        from native.hubs.scaleform.hud.orbital import read_orbital_hud

        module_base = 0x140000000
        game = {'pid': 4242, 'creation': 133000000000000000, 'path': r'C:\Games\EliteDangerous64.exe'}
        holders = {0x1000: 0xA100, 0x2000: 0xA200, 0x3000: 0xA300}
        batch_owners: list[tuple[int, ...]] = []

        class _BatchSess:
            build_id = BUILD_ID
            closed = False
            connection_failed = False
            max_read_batch_items = 64
            max_read_batch_bytes = 32768
            max_read_batch_line_chars = 3960
            command_id = 0

            def __init__(self, *, batch: bool):
                self.game = dict(game)
                self.module_base = module_base
                self.supports_read_batch = batch
                self.supports_fast_packet = True
                self.packet_id = None

            def begin(self, *_a, **_k):
                self.packet_id = 1

            def end_retry(self):
                self.packet_id = None
                return {'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 1.0}

            def discard(self):
                self.packet_id = None

            def read(self, addr, size, slot, owner, span):
                assert addr == owner + 0x3a8 and size == 8
                return struct.pack('<Q', holders[owner])

            def read_batch(self, reqs):
                batch_owners.append(tuple(r[3] for r in reqs))
                return tuple(self.read(*r) for r in reqs)

        group = {
            'settled': True,
            'manager': '0x50000',
            'resources': [
                {'resource': '0x1000', 'node': '0x60000'},
                {'resource': '0x2000', 'node': '0x60020'},
                {'resource': '0x3000', 'node': '0x60040'},
            ],
        }
        probed: list[int] = []
        cls_by_res = {0x1000: 'MainMenuApp', 0x2000: 'StationMenu2App', 0x3000: 'OtherApp'}

        def _fake_chain(_io, _mb, res, _slot, _mgr):
            probed.append(res)
            return {'root': hex(res + 0x100), 'root_owner_slot': hex(res + 0x110), 'holder': hex(holders[res])}

        def _fake_from_display(self_g, root_addr, slot):
            res = root_addr - 0x100
            self_g.nodes[root_addr] = {'address': root_addr, 'owner_slot': slot, 'own_visible': True, 'kind': 'container'}
            return {'as3': res + 0x200, 'traits': res, 'owner_slot': slot, 'display': root_addr, 'own_visible': True}

        # 1. Orbital HUD: matching non-targets (0x1000, 0x2000) skipped; target (0x3000) still probed and excluded from batch.
        cache = UISessionCache(module_base)
        cache.set_resource_class(0x1000, 'MainMenuApp', 0x1100, holder_addr=0xA100)
        cache.set_resource_class(0x2000, 'StationMenu2App', 0x2100, holder_addr=0xA200)
        cache.set_resource_class(0x3000, 'OrbitalHudApp', 0x3100, holder_addr=0xA300)
        cls_by_res[0x3000] = 'OtherApp'  # Target recycled away without stopping early.
        with patch('native.hubs.scaleform.hud.orbital.read_ui_scheduler_components', return_value={'components': [{}]}), \
             patch('native.hubs.scaleform.hud.orbital._read_registered_resources_fast', return_value=group), \
             patch('native.hubs.scaleform.hud.orbital._read_resource_chain_fast', side_effect=_fake_chain), \
             patch('native.hubs.scaleform.discovery_packet.DiscoveryPacket.from_display', _fake_from_display), \
             patch('native.hubs.scaleform.hud.orbital._cached_class_name', side_effect=lambda _g, o, _c: cls_by_res[o['traits']]):
            read_orbital_hud(_BatchSess(batch=True), game=game, cache=cache)
            self.assertEqual(batch_owners, [(0x1000, 0x2000)])
            self.assertEqual(probed, [0x3000])

            # 2. Holder changed on 0x2000 (LFH reuse into OrbitalHudApp): 0x2000 invalidated, traits cleared, and probed.
            cache.class_names[0x9999] = 'StaleTrait'
            cache.set_resource_class(0x3000, 'OtherApp', 0x3100, holder_addr=0xA300)
            holders[0x2000] = 0xB200
            cls_by_res[0x2000] = 'OrbitalHudApp'
            batch_owners.clear()
            probed.clear()
            with patch('native.hubs.scaleform.hud.orbital._read_field_fast', return_value=False):
                snap = read_orbital_hud(_BatchSess(batch=True), game=game, cache=cache)
            self.assertIsNotNone(snap)
            self.assertNotIn(0x9999, cache.class_names)
            self.assertEqual(probed, [0x2000])
            self.assertNotIn(0x1000, probed)
            self.assertEqual(cache.resource_classes[0x2000], 'OrbitalHudApp')
            self.assertEqual(cache.resource_holders[0x2000], 0xB200)

        # 3. Compass: early break only skips verified matching non-targets; changed holder and non-batch both probe.
        cls_by_res = {0x1000: 'CockpitGaugePanelApp', 0x2000: 'MainMenuApp', 0x3000: 'StationMenu2App'}
        holders = {0x1000: 0xA100, 0x2000: 0xB200, 0x3000: 0xA300}
        cache_cmp = UISessionCache(module_base)
        cache_cmp.set_resource_class(0x1000, 'CockpitGaugePanelApp', 0x1100, holder_addr=0xA100)
        cache_cmp.set_resource_class(0x2000, 'MainMenuApp', 0x2100, holder_addr=0xA200)  # stale!
        cache_cmp.set_resource_class(0x3000, 'StationMenu2App', 0x3100, holder_addr=0xA300)  # valid
        batch_owners.clear()
        probed.clear()
        with patch('native.hubs.scaleform.hud.compass.read_ui_scheduler_components', return_value={'components': [{}]}), \
             patch('native.hubs.scaleform.hud.compass._read_registered_resources_fast', return_value=group), \
             patch('native.hubs.scaleform.hud.compass._read_resource_chain_fast', side_effect=_fake_chain), \
             patch('native.hubs.scaleform.discovery_packet.DiscoveryPacket.from_display', _fake_from_display), \
             patch('native.hubs.scaleform.hud.compass._cached_class_name', side_effect=lambda _g, o, _c: cls_by_res[o['traits']]), \
             patch('native.hubs.scaleform.hud.compass._read_reference_fast', side_effect=lambda _g, _o, fld, _c: {'as3': 0x9} if fld == '_content' else None), \
             patch('native.hubs.scaleform.hud.compass._read_target_panel_summary', return_value=(None, None, None)):
            read_compass_state(_BatchSess(batch=True), game=game, cache=cache_cmp)
            self.assertEqual(probed, [0x1000, 0x2000])
            self.assertNotIn(0x3000, probed)

            # Without supports_read_batch, no batch runs and unverified non-targets are still probed (fail-closed).
            batch_owners.clear()
            probed.clear()
            read_compass_state(_BatchSess(batch=False), game=game, cache=cache_cmp)
            self.assertEqual(batch_owners, [])
            self.assertEqual(probed, [0x1000, 0x2000, 0x3000])

    def test_m21_cached_class_name_negative_caches_unqualified_traits(self):
        from elite_access.native_client import NativeReadError
        from native.hubs.scaleform.memory import _cached_class_name

        calls: list[int] = []
        behavior: dict[int, object] = {
            0x10: ValueError('classname_traits_type_unverified'),
            0x20: ValueError('classname_other_error'),
            0x30: NativeReadError('transient_read'),
        }

        class _FakeGraph:
            def class_name(self, item):
                t = item['traits']
                calls.append(t)
                act = behavior[t]
                if isinstance(act, BaseException):
                    raise act
                return act

        g = _FakeGraph()
        cache = UISessionCache(0x140000000)

        with self.assertRaisesRegex(ValueError, '^classname_traits_type_unverified$'):
            _cached_class_name(g, {'traits': 0x10}, cache)
        self.assertIn(0x10, cache.unqualified_traits)
        self.assertEqual(calls, [0x10])

        # Second lookup hits negative cache without calling graph.class_name again.
        with self.assertRaisesRegex(ValueError, '^classname_traits_type_unverified$'):
            _cached_class_name(g, {'traits': 0x10}, cache)
        self.assertEqual(calls, [0x10])

        # Other ValueError and transient NativeReadError must NOT be negative-cached.
        for t, exc_cls in ((0x20, ValueError), (0x30, NativeReadError)):
            with self.assertRaises(exc_cls):
                _cached_class_name(g, {'traits': t}, cache)
            with self.assertRaises(exc_cls):
                _cached_class_name(g, {'traits': t}, cache)
        self.assertNotIn(0x20, cache.unqualified_traits)
        self.assertNotIn(0x30, cache.unqualified_traits)
        self.assertEqual(calls.count(0x20), 2)
        self.assertEqual(calls.count(0x30), 2)

        # invalidate_traits() clears unqualified_traits so recycled traits are re-queried.
        cache.invalidate_traits()
        self.assertEqual(cache.unqualified_traits, set())
        behavior[0x10] = 'RecycledApp'
        self.assertEqual(_cached_class_name(g, {'traits': 0x10}, cache), 'RecycledApp')
        self.assertEqual(calls.count(0x10), 2)

        # clear() also clears unqualified_traits.
        cache.unqualified_traits.add(0x40)
        cache.clear(0x140000000)
        self.assertEqual(cache.unqualified_traits, set())

    def test_map_ui_menu_button_reports_expanded_instead_of_selected(self):
        cases = (
            ('lhs_open', 'leftHandPanel', 'components::LeftHandPanel', None, 'components.itemRenderers::LHSMenuButton', {'subLabel': 'Map mode', 'label': "Pilots' Federation"}, True, True, None, True),
            ('lhs_level0_open', 'leftHandPanel', 'components::LeftHandPanel', ('menuBtnsLevel0', 'core.components::ScrollingList'), 'components.itemRenderers::LHSMenuButton', {'label': 'Bookmarks'}, True, True, None, True),
            ('rhs_open', 'rightHandPanel', 'components::RightHandPanel', None, 'components.itemRenderers::RHSMenuButton', {'label': 'System info'}, True, True, None, True),
            ('lhs_level1_menu_buttons_list', 'leftHandPanel', 'components::LeftHandPanel', ('menuButtonsList', 'components::MenuButtonsAndPanelListComponent'), 'components.itemRenderers::LHSMenuButton', {'label': 'BM Favourite'}, True, True, None, None),
            ('lhs_level1_menu_btns_level1', 'leftHandPanel', 'components::LeftHandPanel', ('menuBtnsLevel1', 'core.components::ScrollingList'), 'components.itemRenderers::LHSMenuButton', {'label': 'BM Settlements Squadron'}, True, True, None, None),
            ('lhs_closed', 'leftHandPanel', 'components::LeftHandPanel', None, 'components.itemRenderers::LHSMenuButton', {'label': 'Bookmarks'}, False, True, None, None),
            ('rhs_closed', 'rightHandPanel', 'components::RightHandPanel', None, 'components.itemRenderers::RHSMenuButton', {'label': 'System info'}, False, True, None, None),
            ('checkbox_on', 'leftHandPanel', 'components::LeftHandPanel', None, 'core.components::CheckboxButton', None, True, True, True, None),
            ('checkbox_off', 'leftHandPanel', 'components::LeftHandPanel', None, 'core.components::CheckboxButton', None, False, True, False, None),
            ('toggle_ds_on', 'leftHandPanel', 'components::LeftHandPanel', None, 'components.itemRenderers::ToggleDSButton', None, True, True, True, None),
        )
        for lang, expanded_tok, collapsed_tok, selected_tok, not_selected_tok in (
            ('ko', '펼쳐짐', '접힘', '선택됨', '선택 해제됨'),
            ('en', 'expanded', 'collapsed', 'selected', 'not selected'),
        ):
            for (
                case_name, panel_name, panel_cls, list_anc, btn_cls, data,
                toggled_val, toggleable_val, exp_toggled, exp_expanded,
            ) in cases:
                with self.subTest(lang=lang, case=case_name), use_language(lang):
                    nodes = {
                        0x01: {'address': 0x01, 'owner_slot': 1, 'name': None, 'kind': 'container', 'own_visible': True},
                        0x02: {'address': 0x02, 'owner_slot': 2, 'name': panel_name, 'kind': 'container', 'own_visible': True},
                        0x03: {'address': 0x03, 'owner_slot': 3, 'name': None, 'kind': 'container', 'own_visible': True},
                        0x04: {'address': 0x04, 'owner_slot': 4, 'name': 'label', 'kind': 'text', 'own_visible': True},
                    }
                    values = {
                        '_isFocused': True,
                        '_enabled': True,
                        '_toggleable': toggleable_val,
                        '_toggled': toggled_val,
                    }
                    if data is not None:
                        values['_data'] = data
                    objs = {
                        0x01: {'as3': 0x101, 'traits': 1, 'owner_slot': 1, 'display': 0x01, 'class': 'components::Content', 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
                        0x02: {'as3': 0x102, 'traits': 2, 'owner_slot': 2, 'display': 0x02, 'class': panel_cls, 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}},
                        0x03: {'as3': 0x103, 'traits': 3, 'owner_slot': 3, 'display': 0x03, 'class': btn_cls, 'own_visible': True, 'values': values},
                    }
                    if list_anc is not None:
                        list_name, list_cls = list_anc
                        nodes[0x05] = {'address': 0x05, 'owner_slot': 5, 'name': list_name, 'kind': 'container', 'own_visible': True}
                        objs[0x05] = {'as3': 0x105, 'traits': 5, 'owner_slot': 5, 'display': 0x05, 'class': list_cls, 'own_visible': True, 'values': {'_isFocused': False, '_isChildFocused': True}}
                        children = {0x01: [nodes[0x02]], 0x02: [nodes[0x05]], 0x05: [nodes[0x03]]}
                    else:
                        children = {0x01: [nodes[0x02]], 0x02: [nodes[0x03]]}
                    texts_map = {}
                    if data is None:
                        children[0x03] = [nodes[0x04]]
                        texts_map[0x04] = 'Filter option'
                    g = _FakeGraph(nodes, objs, children, texts_map)
                    hit = _walk_focus_tree(g, nodes[0x01], root_class='MapUIApp')
                    self.assertIsNotNone(hit)
                    self.assertIs(hit['toggled'], exp_toggled)
                    self.assertIs(hit['expanded'], exp_expanded)
                    snap = UIFocusSnapshot(
                        screen_kind='map_ui',
                        root_class='MapUIApp',
                        screen_label='Galaxy Map',
                        section_name=hit['section_name'],
                        section_label=hit['section_label'],
                        popup_label=hit['popup_label'],
                        control_name=hit['control_name'],
                        control_class=hit['control_class'],
                        texts=hit['texts'] or ('Menu',),
                        toggled=hit['toggled'],
                        expanded=hit['expanded'],
                        enabled=hit['enabled'],
                    )
                    speech = format_ui_focus(snap)
                    if exp_expanded is True:
                        self.assertIn(expanded_tok, speech)
                        self.assertNotIn(selected_tok, speech)
                        self.assertNotIn(not_selected_tok, speech)
                    elif exp_toggled is True:
                        self.assertIn(selected_tok, speech)
                        self.assertNotIn(not_selected_tok, speech)
                        self.assertNotIn(expanded_tok, speech)
                        self.assertNotIn(collapsed_tok, speech)
                    elif exp_toggled is False:
                        self.assertIn(not_selected_tok, speech)
                        self.assertNotIn(expanded_tok, speech)
                        self.assertNotIn(collapsed_tok, speech)
                    else:
                        self.assertNotIn(selected_tok, speech)
                        self.assertNotIn(not_selected_tok, speech)
                        self.assertNotIn(expanded_tok, speech)
                        self.assertNotIn(collapsed_tok, speech)

    def test_main_menu_unfocused_screen_text_fallback_ko_en(self):
        from pathlib import Path
        from unittest.mock import patch
        from elite_access.i18n import use_language
        from native.hubs.scaleform.constants import BUILD_ID
        from native.hubs.scaleform.focus import read_active_ui_focus

        game = {'pid': 123, 'creation': 456, 'path': str(Path(__file__).resolve())}

        class _MockSession:
            module_base = 0x140000000
            build_id = BUILD_ID
            closed = False
            connection_failed = False
            command_id = 0
            def __init__(self):
                self.game = game
            def begin(self, max_cmds, max_ms):
                pass
            def end(self):
                return {'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 1}

        for lang in ('ko', 'en'):
            for with_texts in (True, False):
                with self.subTest(lang=lang, with_texts=with_texts), use_language(lang):
                    nodes = {
                        0x10: {'address': 0x10, 'owner_slot': 1, 'name': None, 'kind': 'container', 'own_visible': True},
                        0x11: {'address': 0x11, 'owner_slot': 2, 'name': 'startLabel', 'kind': 'text', 'own_visible': True},
                        0x12: {'address': 0x12, 'owner_slot': 3, 'name': 'socialLabel', 'kind': 'text', 'own_visible': True},
                        0x13: {'address': 0x13, 'owner_slot': 4, 'name': 'optionsLabel', 'kind': 'text', 'own_visible': True},
                    }
                    objs = {
                        0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 1, 'display': 0x10, 'class': 'MainMenuApp', 'values': {'isOpen': True}},
                    }
                    if with_texts:
                        children = {0x10: [nodes[0x11], nodes[0x12], nodes[0x13]]}
                        texts_map = {0x11: 'START', 0x12: 'SOCIAL', 0x13: 'OPTIONS'}
                    else:
                        children = {0x10: []}
                        texts_map = {}
                    g = _FakeGraph(nodes, objs, children, texts_map)
                    chain = {'root': 0x10}
                    chosen = (1, 'MainMenuApp', 'main_menu', 'Main Menu', g, chain, objs[0x10])
                    with (
                        patch('native.hubs.scaleform.focus._select_active_root', return_value=chosen),
                        patch('native.hubs.scaleform.focus._read_focus_via_focus_manager', return_value=None),
                    ):
                        snap = read_active_ui_focus(_MockSession(), game=game)
                    if with_texts:
                        self.assertIsNotNone(snap)
                        self.assertEqual(snap.screen_kind, 'main_menu')
                        self.assertEqual(snap.root_class, 'MainMenuApp')
                        self.assertEqual(snap.control_name, None)
                        self.assertEqual(snap.control_class, 'MainMenuApp')
                        self.assertEqual(snap.texts, ('START', 'SOCIAL', 'OPTIONS'))
                    else:
                        self.assertIsNone(snap)

    def test_chase_fast_path_for_resource_chain_and_ancestor_walk(self):
        import struct
        from native.collector.packet_session import Limits, WatchReads
        from native.hubs.scaleform.constants import BUILD_ID, VT
        from native.hubs.scaleform.focus_manager import _resolve_ancestors_fast
        from native.hubs.scaleform.models import UISessionCache
        from native.hubs.scaleform.resources import _STAGE_VTABLE_RVA, _read_resource_chain_fast
        from native.tests.fixtures_scaleform import RegisteredOptionsMemory

        # 1. _read_resource_chain_fast with supports_chase=True executes 1 chase and matches serial output.
        rom = RegisteredOptionsMemory()
        chase_calls: list[dict] = []

        class _ChaseRomSession:
            module_base = rom.module_base
            supports_read_batch = True
            supports_chase = True
            max_read_batch_items = 64
            max_read_batch_bytes = 32768
            max_read_batch_line_chars = 3960
            command_id = 0

            def __init__(self, *, force_stop_reason: str = 'completed') -> None:
                self.force_stop_reason = force_stop_reason
                self.serial_calls = 0

            def read(self, *req):
                self.serial_calls += 1
                return rom.read(*req)

            def read_batch(self, reqs):
                self.serial_calls += 1
                return tuple(rom.read(*req) for req in reqs)

            def chase(self, spec: dict):
                chase_calls.append(spec)
                cur = spec['start_addr']
                slot = spec['owner_slot']
                hops = []
                for step in spec['steps']:
                    vt = struct.unpack('<Q', rom.read(cur, 8, slot, cur, step['span']))[0]
                    assert vt == rom.module_base + step['expected_vtable_rva']
                    caps = tuple(
                        rom.read(cur + off, sz, slot, cur, step['span'])
                        for off, sz in step.get('captures', ())
                    )
                    hops.append({'addr': cur, 'owner_slot': slot, 'captures': caps})
                    if step['next_off'] == 0xFFFFFFFF:
                        break
                    next_slot = cur + step['next_off']
                    cur = struct.unpack('<Q', rom.read(next_slot, 8, slot, cur, step['span']))[0]
                    slot = next_slot
                return {'stop_reason': self.force_stop_reason, 'hops': tuple(hops)}

        s_chase = _ChaseRomSession()
        io_chase = WatchReads(s_chase, Limits(max_requests=200, max_seconds=5.0), emit=None)
        chain_chase = _read_resource_chain_fast(
            io_chase, rom.module_base, rom.resource, rom.button_nodes[0] + 16, rom.manager,
        )
        self.assertEqual(s_chase.serial_calls, 0)
        self.assertEqual(len(chase_calls), 1)
        self.assertEqual(int(chain_chase['root'], 0), rom.root)
        self.assertEqual(int(chain_chase['root_owner_slot'], 0), rom.stage + 0x110)

        with self.assertRaisesRegex(ValueError, '^registered_ui_resource_manager_mismatch$'):
            _read_resource_chain_fast(
                io_chase, rom.module_base, rom.resource, rom.button_nodes[0] + 16, rom.manager + 0x100,
            )
        s_bad = _ChaseRomSession(force_stop_reason='null_ptr')
        io_bad = WatchReads(s_bad, Limits(max_requests=200, max_seconds=5.0), emit=None)
        with self.assertRaisesRegex(ValueError, '^registered_ui_resource_chain_incomplete$'):
            _read_resource_chain_fast(
                io_bad, rom.module_base, rom.resource, rom.button_nodes[0] + 16, rom.manager,
            )

        # 2. _resolve_ancestors_fast cold walk uses 1 repeating chase (stage stop_addr or fast soft mode).
        mb = 0x140000000
        stage_addr = 0x50000
        root_disp = 0x51000
        mid_disp = 0x52000
        foc_disp = 0x53000
        mem_map: dict[int, bytearray] = {}
        for addr, parent in ((root_disp, stage_addr), (mid_disp, root_disp), (foc_disp, mid_disp)):
            buf = bytearray(0xe8)
            struct.pack_into('<Q', buf, 0, mb + (VT['container'] if addr != stage_addr else _STAGE_VTABLE_RVA))
            struct.pack_into('<Q', buf, 0x38, parent)
            struct.pack_into('<H', buf, 0x6a, 0x4000)
            mem_map[addr] = buf
        stage_buf = bytearray(0x118)
        struct.pack_into('<Q', stage_buf, 0, mb + _STAGE_VTABLE_RVA)
        mem_map[stage_addr] = stage_buf

        class _AncSession:
            module_base = mb
            build_id = BUILD_ID
            supports_read_batch = True
            supports_chase = True
            _packet_fast_mode = True
            max_read_batch_items = 64
            max_read_batch_bytes = 32768
            max_read_batch_line_chars = 3960
            command_id = 0

            def __init__(self, *, use_chase: bool) -> None:
                self.supports_chase = use_chase
                self.read_calls = 0
                self.chase_specs: list[dict] = []

            def read(self, addr, size, *_rest):
                self.read_calls += 1
                return bytes(mem_map[addr][:size])

            def read_batch(self, reqs):
                return tuple(self.read(*r) for r in reqs)

            def chase(self, spec: dict):
                self.chase_specs.append(spec)
                cur = spec['start_addr']
                slot = spec['owner_slot']
                step = spec['steps'][0]
                hops = []
                for _ in range(spec['max_hops']):
                    if cur == spec.get('stop_addr') and spec.get('stop_addr'):
                        return {'stop_reason': 'stop_addr', 'hops': tuple(hops)}
                    vt = struct.unpack('<Q', mem_map[cur][:8])[0]
                    if vt != mb + step['expected_vtable_rva']:
                        return {'stop_reason': 'vtable_mismatch', 'hops': tuple(hops)}
                    caps = tuple(bytes(mem_map[cur][off:off + sz]) for off, sz in step['captures'])
                    hops.append({'addr': cur, 'owner_slot': slot, 'captures': caps})
                    slot = cur + step['next_off']
                    cur = struct.unpack('<Q', mem_map[cur][step['next_off']:step['next_off'] + 8])[0]
                return {'stop_reason': 'max_hops', 'hops': tuple(hops)}

        for with_stage_node in (True, False):
            s_ch = _AncSession(use_chase=True)
            s_ser = _AncSession(use_chase=False)
            io_ch = WatchReads(s_ch, Limits(max_requests=200, max_seconds=5.0), emit=None)
            io_ser = WatchReads(s_ser, Limits(max_requests=200, max_seconds=5.0), emit=None)
            g_ch = type('_G', (), {'io': io_ch, 'base': mb, 'nodes': {root_disp: {'parent': stage_addr}} if with_stage_node else {}, 'instances': {}})()
            g_ser = type('_G', (), {'io': io_ser, 'base': mb, 'nodes': {}, 'instances': {}})()
            foc_node = {'address': foc_disp, 'parent': mid_disp}
            res_ch = _resolve_ancestors_fast(g_ch, foc_node, root_display=root_disp, holder=0x60000, root_class='OptionsApp', cache=UISessionCache(mb))
            res_ser = _resolve_ancestors_fast(g_ser, foc_node, root_display=root_disp, holder=0x60000, root_class='OptionsApp', cache=UISessionCache(mb))
            self.assertIsNotNone(res_ch)
            self.assertEqual(res_ch, res_ser)
            self.assertEqual(s_ch.read_calls, 0)
            self.assertEqual(len(s_ch.chase_specs), 1)
            self.assertEqual(s_ch.chase_specs[0]['soft'], not with_stage_node)

    def test_walk_list_fast_path_for_registered_resources(self):
        import struct
        from native.collector.packet_session import Limits, WatchReads
        from native.hubs.scaleform.resources import _read_registered_resources_fast
        from native.tests.fixtures_scaleform import GroupMemory

        def _make_walk_session(gm, *, override_stop: str | None = None, corrupt_node0_prior: bool = False):
            class _WalkGroupSession:
                module_base = gm.module_base
                supports_read_batch = True
                supports_walk_list = True
                max_read_batch_items = 64
                max_read_batch_bytes = 32768
                max_read_batch_line_chars = 3960
                command_id = 0

                def __init__(self) -> None:
                    self.node_reads = 0
                    self.walk_specs: list[dict] = []

                def read(self, *req):
                    if req[0] in gm.nodes:
                        self.node_reads += 1
                    return gm.read(*req)

                def read_batch(self, reqs):
                    return tuple(self.read(*req) for req in reqs)

                def walk_list(self, spec: dict):
                    self.walk_specs.append(spec)
                    cur = spec['head_addr']
                    slot = spec['owner_slot']
                    nodes = []
                    while cur != spec['sentinel'] and len(nodes) < spec['max_nodes']:
                        raw = gm.raw(cur, 24)
                        if corrupt_node0_prior and len(nodes) == 0:
                            nxt, _pr, itm = struct.unpack_from('<3Q', raw, 0)
                            raw = struct.pack('<3Q', nxt, 0x12340, itm)
                        nxt = struct.unpack_from('<Q', raw, 0)[0]
                        nodes.append({'addr': cur, 'owner_slot': slot, 'next': nxt, 'bytes': raw})
                        slot = cur
                        cur = nxt
                    stop = override_stop or ('completed' if (len(nodes) >= spec['max_nodes'] and cur == spec['sentinel']) else ('max_nodes' if cur != spec['sentinel'] else 'sentinel'))
                    return {'stop_reason': stop, 'nodes': tuple(nodes)}

            return _WalkGroupSession()

        # 1. Exact parity with sequential walk + _button_group_meta populated + 0 node reads
        gm = GroupMemory(count=3)
        s_wl = _make_walk_session(gm)
        io_wl = WatchReads(s_wl, Limits(max_requests=200, max_seconds=5.0), emit=None)
        res_wl = _read_registered_resources_fast(io_wl, gm.module_base, gm.descriptor)

        gm_ser = GroupMemory(count=3)
        gm_ser.supports_walk_list = False
        io_ser = WatchReads(gm_ser, Limits(max_requests=200, max_seconds=5.0), emit=None)
        res_ser = _read_registered_resources_fast(io_ser, gm_ser.module_base, gm_ser.descriptor)

        self.assertEqual(res_wl, res_ser)
        self.assertEqual(s_wl.node_reads, 0)
        self.assertEqual(len(s_wl.walk_specs), 1)
        self.assertEqual(io_wl._button_group_meta[gm.manager], io_ser._button_group_meta[gm_ser.manager])

        # 2. Exact 32-node boundary returning stop_reason='completed' succeeds
        gm32 = GroupMemory(count=32)
        s_32 = _make_walk_session(gm32)
        io_32 = WatchReads(s_32, Limits(max_requests=200, max_seconds=5.0), emit=None)
        res_32 = _read_registered_resources_fast(io_32, gm32.module_base, gm32.descriptor)
        self.assertEqual(len(res_32['resources']), 32)
        self.assertEqual(len(io_32._button_group_meta[gm32.manager]['list_nodes']), 32)

        # 3. Node 0 prior != sentinel raises button_node_previous_mismatch
        s_bad_p0 = _make_walk_session(gm, corrupt_node0_prior=True)
        io_bad_p0 = WatchReads(s_bad_p0, Limits(max_requests=200, max_seconds=5.0), emit=None)
        with self.assertRaisesRegex(ValueError, '^button_node_previous_mismatch$'):
            _read_registered_resources_fast(io_bad_p0, gm.module_base, gm.descriptor)

        # 4. Stop reason error mappings match sequential walk strings
        for stop_reason, expected_err in (
            ('max_nodes', 'button_node_limit'),
            ('cycle', 'button_node_cycle'),
            ('backlink_mismatch', 'button_node_previous_mismatch'),
            ('invalid_pointer', 'registered_ui_invalid_button_node'),
        ):
            with self.subTest(stop_reason=stop_reason):
                s_err = _make_walk_session(gm, override_stop=stop_reason)
                io_err = WatchReads(s_err, Limits(max_requests=200, max_seconds=5.0), emit=None)
                with self.assertRaisesRegex(ValueError, f'^{expected_err}$'):
                    _read_registered_resources_fast(io_err, gm.module_base, gm.descriptor)

    def test_stage2_bridge_batch_and_discovery_256k_cap(self):
        import struct
        from unittest.mock import patch
        from native.hubs.scaleform.constants import BUILD_ID, VT
        from native.hubs.scaleform.discovery_packet import DiscoveryPacket
        from native.hubs.scaleform.menu_packet import MenuPacket

        mb = 0x140000000
        addr = 0x100000
        slot = 0x90000
        idx = 0x50
        iface = addr + 4 * idx
        inst = 0x200000
        traits = 0x300000
        mem = {
            (iface, 32): struct.pack('<4Q', mb + VT['movieclip_bridge'], 0, inst, addr),
            (inst, 8): struct.pack('<Q', mb + 0x04ec3fe0),
            (inst + 0x28, 8): struct.pack('<Q', traits),
            (inst + 0x88, 8): struct.pack('<Q', addr),
            (inst + 0x90, 1): b'\x01',
        }

        class _BatchBridgeIO:
            limits = type('_L', (), {'max_nodes': 64, 'max_depth': 8, 'max_children': 64, 'max_string_bytes': 256})()
            session = type('_S', (), {'supports_read_batch': True, 'build_id': BUILD_ID, 'effective_max_batch_bytes': 262144})()

            def __init__(self) -> None:
                self.read_calls: list[tuple] = []
                self.many_calls: list[tuple] = []

            def read(self, a, sz, *_rest):
                self.read_calls.append((a, sz))
                return mem[(a, sz)]

            def read_many(self, keys):
                self.many_calls.append(tuple(keys))
                return tuple(mem[(k[0], k[1])] for k in keys)

        io = _BatchBridgeIO()
        mp = MenuPacket(io, mb, ())
        mp.catalogs[traits] = {'containers': [{'slots': [{'name': '_isFocused', 'storage': 'boolean', 'offset_or_index': 0x90, 'row_address': hex(traits + 0x40)}]}]}
        mp.classes[traits] = {'qualified_name': 'pkg::Btn'}
        node = {'address': addr, 'owner_slot': slot, 'kind': 'container', 'bridge_index': idx}
        res = mp.bridge(node)
        self.assertIsNotNone(res)
        self.assertEqual(int(res['as3'], 0), inst)
        # Reused node['bridge_index'] (no +0x6d read) and batched the 3 instance reads in 1 read_many call
        self.assertEqual(io.read_calls, [(iface, 32), (inst + 0x90, 1)])
        self.assertEqual(len(io.many_calls), 1)
        self.assertEqual([k[0] for k in io.many_calls[0]], [inst, inst + 0x28, inst + 0x88])

        # Precedence preserved: bad vtable takes precedence over traits == 0 and bad backlink
        mem[(inst, 8)] = struct.pack('<Q', mb + 0x9999)
        mem[(inst + 0x28, 8)] = struct.pack('<Q', 0)
        mem[(inst + 0x88, 8)] = struct.pack('<Q', 0x1111)
        with self.assertRaisesRegex(ValueError, '^as3_instance_type_unverified$'):
            mp.bridge(node)

        # Valid vtable + bad backlink + traits == 0 -> backlink mismatch takes precedence over traits absent
        mem[(inst, 8)] = struct.pack('<Q', mb + 0x04ec3fe0)
        with self.assertRaisesRegex(ValueError, '^as3_instance_native_backlink_mismatch$'):
            mp.bridge(node)

        # Valid vtable + valid backlink + traits == 0 -> as3_traits_absent
        mem[(inst + 0x88, 8)] = struct.pack('<Q', addr)
        with self.assertRaisesRegex(ValueError, '^as3_traits_absent$'):
            mp.bridge(node)

        # DiscoveryPacket.ensure_catalog unlocks 256 KiB cap via resolve_batch_limits(sess)[1]
        io._check_abort = lambda: None
        dp = DiscoveryPacket(io, mb)
        dp.instances[inst] = {'as3': inst, 'traits': traits, 'owner_slot': slot, 'display': addr, 'own_visible': True}
        seen_rm: list[int | None] = []
        with patch.object(dp.menu, 'check_slot_chain', return_value=1), \
             patch('native.hubs.scaleform.discovery_packet.catalog_slots',
                   side_effect=lambda *_a, read_many=None, **_kw: seen_rm.append(getattr(read_many, 'max_batch_bytes', None)) or {'containers': ()}):
            dp.ensure_catalog(traits, inst)
        self.assertEqual(seen_rm, [262144])

    def test_stage2_screens_and_telemetry_batching_with_monkeypatch_seams(self):
        import struct
        from unittest.mock import patch
        from native.hubs.scaleform.constants import BUILD_ID, TEXT_INSTANCE_VTABLE
        from native.hubs.scaleform.hud.telemetry import _batch_text_refs
        from native.hubs.scaleform.screens import fire_groups as fg_mod
        from native.hubs.scaleform.screens import location_details as ld_mod

        # 1. location_details: batches visible container siblings and respects _safe_from_display monkeypatch
        popup_n = {'address': 0x10, 'owner_slot': 0x1, 'name': 'popup', 'kind': 'container', 'own_visible': True}
        hidden_n = {'address': 0x20, 'owner_slot': 0x2, 'name': 'hidden', 'kind': 'container', 'own_visible': False}
        btn_lbl_n = {'address': 0x30, 'owner_slot': 0x3, 'name': 'buttonsLabel', 'kind': 'container', 'own_visible': True}
        stat_n = {'address': 0x40, 'owner_slot': 0x4, 'name': 'stat0', 'kind': 'container', 'own_visible': True}
        lbl_n = {'address': 0x41, 'owner_slot': 0x5, 'name': 'labelField', 'kind': 'text', 'own_visible': True}
        val_n = {'address': 0x42, 'owner_slot': 0x6, 'name': 'valueField', 'kind': 'text', 'own_visible': True}
        stat2_n = {'address': 0x50, 'owner_slot': 0x7, 'name': 'stat1', 'kind': 'container', 'own_visible': True}
        lbl2_n = {'address': 0x51, 'owner_slot': 0x8, 'name': 'labelField', 'kind': 'text', 'own_visible': True}
        val2_n = {'address': 0x52, 'owner_slot': 0x9, 'name': 'valueField', 'kind': 'text', 'own_visible': True}
        g_ld = _FakeGraph(
            {n['address']: n for n in (popup_n, hidden_n, btn_lbl_n, stat_n, lbl_n, val_n, stat2_n, lbl2_n, val2_n)},
            {
                0x10: {'as3': 0x110, 'traits': 1, 'owner_slot': 0x1, 'display': 0x10, 'class': 'popups::InfoPopup'},
                0x40: {'as3': 0x140, 'traits': 2, 'owner_slot': 0x4, 'display': 0x40, 'class': 'LocationPanelStat'},
                0x50: {'as3': 0x150, 'traits': 2, 'owner_slot': 0x7, 'display': 0x50, 'class': 'LocationPanelStat'},
            },
            {0x10: [hidden_n, btn_lbl_n, stat_n, stat2_n], 0x40: [lbl_n, val_n], 0x50: [lbl2_n, val2_n]},
            {0x41: 'Security', 0x42: 'High', 0x51: 'Economy', 0x52: 'Industrial'},
        )
        batch_calls: list[list[int]] = []
        orig_batch = ld_mod._batch_from_display

        def _spy_batch(gr, items):
            batch_calls.append([it['address'] for it in items])
            return orig_batch(gr, items)

        with patch.object(ld_mod, '_batch_from_display', side_effect=_spy_batch):
            out_ld = ld_mod._peek_location_details(g_ld, ((popup_n, 'popups::InfoPopup'),), (), None, None)
        self.assertEqual(out_ld, 'Economy: Industrial. Security: High.')
        self.assertEqual(batch_calls, [[0x40, 0x50]])

        # Monkeypatching _safe_from_display bypasses _batch_from_display
        seen_safe: list[int] = []
        with patch.object(ld_mod, '_batch_from_display', side_effect=AssertionError('must honor monkeypatch')), \
             patch.object(ld_mod, '_safe_from_display', side_effect=lambda gr, nd: seen_safe.append(nd['address']) or gr.from_display(nd['address'], nd['owner_slot'])):
            out_mp = ld_mod._peek_location_details(g_ld, ((popup_n, 'popups::InfoPopup'),), (), None, None)
        self.assertEqual(out_mp, 'Economy: Industrial. Security: High.')
        self.assertIn(0x40, seen_safe)

        # 2. fire_groups: _cell_states_batch handles int32, uint32, text fallback, and _read_field_fast monkeypatch
        box_a = {'address': 0xA0, 'owner_slot': 0xA0, 'kind': 'container', 'own_visible': True}
        box_b = {'address': 0xB0, 'owner_slot': 0xB0, 'kind': 'container', 'own_visible': True}
        box_c = {'address': 0xC0, 'owner_slot': 0xC0, 'kind': 'container', 'own_visible': True}
        txt_c = {'address': 0xC1, 'owner_slot': 0xC1, 'name': 'txt', 'kind': 'text', 'own_visible': True}
        obj_a = {'as3': 0x1000, 'traits': 0x10, 'owner_slot': 0xA0}
        obj_b = {'as3': 0x2000, 'traits': 0x20, 'owner_slot': 0xB0}
        obj_c = {'as3': 0x3000, 'traits': 0x30, 'owner_slot': 0xC0}
        fg_mem = {
            0x1040: struct.pack('<i', 1),  # int32 primary
            0x2044: struct.pack('<I', 2),  # uint32 secondary
        }

        class _FgGraph:
            def __init__(self) -> None:
                self.many_calls: list[tuple] = []
                self.io = type('_IO', (), {
                    'read_many': lambda _s, keys: self.many_calls.append(tuple(keys)) or tuple(fg_mem[k[0]] for k in keys),
                    'read': lambda _s, a, *_r: fg_mem[a],
                })()
                self.menu = _FakeMenu({0xC0: (txt_c,)}, {0xC1: '1'})

            def ensure_catalog(self, traits, _as3):
                if traits == 0x10:
                    return {'containers': [{'slots': [{'name': '_currentState', 'storage': 'int32', 'offset_or_index': 0x40}]}]}
                if traits == 0x20:
                    return {'containers': [{'slots': [{'name': '_currentState', 'storage': 'uint32', 'offset_or_index': 0x44}]}]}
                return {'containers': [{'slots': []}]}

        g_fg = _FgGraph()
        cache_fg = UISessionCache(0x140000000)
        states = fg_mod._cell_states_batch(g_fg, [(box_a, obj_a), (box_b, obj_b), (box_c, obj_c)], cache_fg)
        self.assertEqual(states, (1, 2, 1))
        self.assertEqual(len(g_fg.many_calls), 1)
        self.assertEqual([k[0] for k in g_fg.many_calls[0]], [0x1040, 0x2044])

        # Monkeypatching _read_field_fast falls back to per-cell _read_field_fast
        with patch.object(fg_mod, '_read_field_fast', return_value=2) as rf_mock:
            states_mp = fg_mod._cell_states_batch(g_fg, [(box_a, obj_a), (box_b, obj_b)], cache_fg)
        self.assertEqual(states_mp, (2, 2))
        self.assertEqual(rf_mock.call_count, 2)

        # 3. telemetry: _batch_text_refs batches pointer + vtable waves and respects _read_text_ref monkeypatch
        mb = 0x140000000
        t_owner = {'as3': 0x50000, 'traits': 0x50, 'owner_slot': 0x50008}
        t_mem = {
            0x50010: struct.pack('<Q', 0x60000),
            0x50018: struct.pack('<Q', 0x61000),
            0x60000: struct.pack('<Q', mb + TEXT_INSTANCE_VTABLE),
            0x61000: struct.pack('<Q', mb + TEXT_INSTANCE_VTABLE),
        }

        class _TelGraph:
            base = mb
            nodes = {}

            def __init__(self) -> None:
                self.many_calls: list[tuple] = []
                self.io = type('_IO', (), {
                    'read_many': lambda _s, keys: self.many_calls.append(tuple(keys)) or tuple(t_mem[k[0]] for k in keys),
                    'read': lambda _s, a, *_r: t_mem[a],
                })()

            def ensure_catalog(self, _traits, _as3):
                return {'containers': [{'slots': [
                    {'name': 'f1', 'storage': 'reference_wrapper', 'offset_or_index': 0x10},
                    {'name': 'f2', 'storage': 'reference_wrapper', 'offset_or_index': 0x18},
                ]}]}

            def instance(self, child, _slot, *, text=False):
                assert text is True
                return {'own_visible': True, 'text': 'Alpha' if child == 0x60000 else 'Beta'}

        g_tel = _TelGraph()
        cache_tel = UISessionCache(mb)
        out_tel = _batch_text_refs(g_tel, t_owner, ('f1', 'f2'), cache_tel)
        self.assertEqual(out_tel, {'f1': 'Alpha', 'f2': 'Beta'})
        self.assertEqual(len(g_tel.many_calls), 2)

        from native.hubs.scaleform.hud import telemetry as tel_mod
        with patch.object(tel_mod, '_read_text_ref', side_effect=lambda _g, _o, fld, _c: f'mp:{fld}') as rt_mock:
            out_tel_mp = _batch_text_refs(g_tel, t_owner, ('f1', 'f2'), cache_tel)
        self.assertEqual(out_tel_mp, {'f1': 'mp:f1', 'f2': 'mp:f2'})
        self.assertEqual(rt_mock.call_count, 2)


if __name__ == '__main__':
    unittest.main()
