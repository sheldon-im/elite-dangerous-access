"""Fire Groups tab: each cell is read on its own, and Left Alt + arrows read the summary."""
from __future__ import annotations

from pathlib import Path
import struct
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from elite_access.i18n import use_language
from elite_access.line_reader import LineReader
from elite_access.ui import UIProvider
from native.help_menu_probe import VECTOR_OBJECT_VTABLE, VECTOR_STORAGE_VTABLE
from native.scaleform.focus_format import format_ui_focus
from native.scaleform.focus_walk import _walk_focus_tree
from native.scaleform.models import UIFocusSnapshot
from native.scaleform.screens import fire_groups
from native.scaleform.screens.fire_groups import FireGroupRow, _number_rows, _renderer_order, summary_lines

BEAM = [('Pulse Laser', '1G'), ('Pulse Laser', '1G')]
UTILITY = [('Data Link Scanner', '0I'), ('D-Scanner', '0I')]


class _Graph:
    """The tab as the game builds it, where most containers have no name of their own.

    ``swapped`` puts the row parts in memory from last to first.
    """

    def __init__(self, columns, cells, focus, *, swapped=False, order=True):
        self.objects, self.kids, self.texts, self.count = {}, {}, {}, 0
        self.menu = SimpleNamespace(children=lambda n: self.kids.get(n['address'], []),
                                    text=lambda n: self.texts[n['address']])
        self.nodes = {}
        sections, at = [], 0
        for names in (BEAM, UTILITY):
            rows = []
            for i, (name, rating) in enumerate(names):
                boxes = []
                for col, state in enumerate(cells[at]):
                    mark = self.part('focusIndicator', visible=(at, col) == focus)
                    number = [self.text(None, str(state))] if state else []
                    boxes.append(self.part(None, [mark, *number], 'components.fireGroups::FireGroupSelector',
                                           _currentState=state))
                rows.append(self.part(None, [
                    self.text('label', name), self.part('classRatingIcon', [self.text('label', rating)]), *boxes,
                ], 'components.fireGroups::FireGroupRow', _isFocused=False))
                at += 1
            scripts = [self.objects[r['address']]['as3'] for r in rows]
            holder = self.part(None, rows[::-1] if swapped else rows)
            first = at - len(names)
            index = focus[0] - first if first <= focus[0] < at else 0
            menu = self.part(None, [holder], 'core.components::VMenu', _focusedIndex=index,
                             **({'_visibleItemRenderers': scripts} if order else {}))
            header = self.part(None, [self.text('label', 'Beam')], 'components.fireGroups::FireGroupSeparator')
            sections.append(self.part(None, [header, menu], 'components.fireGroups::FireGroup'))
        box = self.part(None, [self.part(None, sections)], 'core.components::Box')
        pane = self.part(None, [self.part(None, [box])],
                         'components.fireGroups::FireGroupVDataPane')
        heads = [self.part(None, [self.text('label', c)], 'components.fireGroups::FireGroupColumn') for c in columns]
        self.panel = self.part('fireGroupManagementPanel', [*heads, pane], 'components.panels::FireGroupManagementPanel')

    def _node(self, name, kind, visible=True):
        self.count += 1
        node = {'address': self.count * 0x10, 'owner_slot': self.count * 0x10 + 8, 'name': name, 'kind': kind,
                'own_visible': visible}
        self.nodes[node['address']] = node
        return node

    def text(self, name, value):
        node = self._node(name, 'text')
        self.texts[node['address']] = value
        return node

    def part(self, name, kids=(), cls=None, visible=True, **values):
        node = self._node(name, 'container', visible)
        self.kids[node['address']] = list(kids)
        if cls:
            self.objects[node['address']] = {
                'as3': node['address'] + 0x100000, 'traits': len(cls), 'owner_slot': node['owner_slot'],
                'display': node['address'], 'class': cls, 'values': values}
        return node

    def from_display(self, address, _slot):
        if address not in self.objects:
            raise ValueError('no_script')
        return self.objects[address]

    def class_name(self, obj):
        return obj['class']

    def value(self, obj, name, _kind):
        if name not in obj['values']:
            raise ValueError('missing')
        return obj['values'][name]

    def binding(self, *_args):
        return 0

    def reference(self, *_args):
        raise ValueError('missing_ref')


def _hit(cells, focus, columns=('A', '+'), **kwargs):
    graph = _Graph(columns, cells, focus, **kwargs)
    return _walk_focus_tree(graph, graph.panel)


def _snap(hit):
    return UIFocusSnapshot(
        screen_kind='cockpit_panel', root_class='CockpitInternalPanelApp', screen_label='Internal Panel',
        section_name=hit['section_name'], section_label=hit['section_label'], popup_label=None,
        control_name=hit['control_name'], control_class=hit['control_class'], texts=hit['texts'],
        focused_index=hit['focused_index'], reader_lines=hit['reader_lines'])


START = [(1, 0), (1, 0), (0, 0), (0, 0)]


class FireGroupTests(unittest.TestCase):
    def setUp(self):
        lang = use_language('en')
        lang.__enter__()
        self.addCleanup(lang.__exit__, None, None, None)

    def test_a_cell_never_speaks_the_number_of_another_group(self):
        self.assertEqual(_hit(START, (0, 1))['texts'], ('First Pulse Laser', '1G', 'new group', 'empty'))
        self.assertEqual(_hit([(1, 2, 0), *[(0, 0, 0)] * 3], (0, 1), ('A', 'B', '+'))['texts'],
                         ('First Pulse Laser', '1G', 'group B', 'secondary fire'))

    def test_first_and_second_follow_the_screen_when_the_parts_change_places(self):
        for swapped in (False, True):
            for row, name in ((0, 'First Pulse Laser'), (1, 'Second Pulse Laser'), (3, 'D-Scanner')):
                with self.subTest(swapped=swapped, row=row):
                    self.assertEqual(_hit(START, (row, 0), swapped=swapped)['texts'][0], name)

    def test_no_first_or_second_and_no_summary_without_the_screen_order(self):
        hit = _hit(START, (1, 0), order=False)
        self.assertEqual(hit['texts'], ('Pulse Laser', '1G', 'group A', 'primary fire'))
        self.assertEqual(hit['reader_lines'], ())

    def test_space_says_only_what_changed(self):
        before = _snap(_hit(START, (1, 0)))
        after = _snap(_hit([(1, 0), (2, 0), (0, 0), (0, 0)], (1, 0), swapped=True))
        self.assertEqual(format_ui_focus(before, prev_obs=_snap(_hit(START, (0, 0)))),
                         'Second Pulse Laser, 1G, group A, primary fire')
        self.assertEqual(format_ui_focus(after, prev_obs=before), 'secondary fire')
        self.assertEqual(format_ui_focus(after, prev_obs=after), 'Second Pulse Laser, 1G, group A, secondary fire')
        self.assertIn('Second Pulse Laser', format_ui_focus(after, prev_obs=before, full=True))
        # Moving from one laser to the other is not a change of the cell, even when the values differ.
        self.assertIn('Second Pulse Laser', format_ui_focus(after, prev_obs=_snap(_hit(START, (0, 0)))))
        # The first assignment in the last column makes a new group.
        new = _snap(_hit(START, (3, 1)))
        made = _snap(_hit([(1, 0, 0), (1, 0, 0), (0, 0, 0), (0, 1, 0)], (3, 1), ('A', 'B', '+')))
        self.assertEqual(format_ui_focus(made, prev_obs=new), 'group B, primary fire')

    def test_summary_has_two_lines_for_each_group_and_one_for_the_rest(self):
        cells = [(1, 0, 0), (1, 1, 0), (0, 2, 0), (0, 0, 0)]
        self.assertEqual(_hit(cells, (0, 0), ('A', 'B', '+'))['reader_lines'], (
            'Group A, primary: 2 Pulse Lasers',
            'Group A, secondary: nothing',
            'Group B, primary: Second Pulse Laser',
            'Group B, secondary: Data Link Scanner',
            'Not assigned: D-Scanner',
        ))

    def test_summary_is_left_out_when_a_cell_is_unknown(self):
        rows = _number_rows([FireGroupRow(1, 'Pulse Laser', (1, 0)), FireGroupRow(2, 'D-Scanner', (None, 0))])
        self.assertEqual(summary_lines(rows, ['A', '+']), ())
        self.assertEqual(summary_lines(rows[:1], ['A', '+'])[0], 'Group A, primary: Pulse Laser')

    def test_left_alt_arrows_read_the_summary_and_keep_abbreviations_whole(self):
        provider = UIProvider('.', host_check=lambda *a, **k: True)
        self.assertIsNone(provider.current_reader_lines())
        snap = _snap(_hit(START, (0, 0)))
        provider._current_snapshot = provider._prev_announced = snap
        self.assertEqual(provider.current_reader_lines(), snap.reader_lines)
        provider._clear_live_locked(keep_history=True)
        self.assertEqual(provider.current_reader_lines(), snap.reader_lines)
        reader = LineReader()
        self.assertTrue(reader.set_text(('Not assigned: Comp. Scanner, D-Scanner', 'x')))
        self.assertEqual(reader.move(1), 'Not assigned: Comp. Scanner, D-Scanner')


class RendererOrderTests(unittest.TestCase):
    """The list of rows as the game stores it: a head, then 32 bytes for each value."""

    BASE, VECTOR, VALUES = 0x140000000, 0x20000, 0x30000

    def _order(self, rows, *, vtable=VECTOR_OBJECT_VTABLE, storage=VECTOR_STORAGE_VTABLE, kind=0x0C):
        head = bytearray(0x78)
        struct.pack_into('<Q', head, 0, self.BASE + vtable)
        struct.pack_into('<Q', head, 0x40, self.BASE + storage)
        struct.pack_into('<QQ', head, 0x58, self.VALUES, len(rows))
        values = b''.join(struct.pack('<QQQQ', kind, 0, ptr, 0) for ptr in rows)
        memory = {self.VECTOR: bytes(head), self.VALUES: values}
        graph = SimpleNamespace(base=self.BASE, ensure_catalog=None, io=SimpleNamespace(
            read=lambda address, size, *_owner: memory[address][:size]))
        original = fire_groups._read_plain_ref_ptr
        fire_groups._read_plain_ref_ptr = lambda *_a: (self.VECTOR, 0x10008)
        self.addCleanup(setattr, fire_groups, '_read_plain_ref_ptr', original)
        return _renderer_order(graph, {'as3': 0x10000, 'owner_slot': 8, 'traits': 1}, None)

    def test_reads_the_rows_in_order_and_refuses_anything_odd(self):
        rows = [0x50000, 0x40000]
        self.assertEqual(self._order(rows), rows)
        self.assertIsNone(self._order(rows, vtable=0x10))
        self.assertIsNone(self._order(rows, kind=2))
        self.assertIsNone(self._order(rows, storage=0x10))
        self.assertIsNone(self._order([0x50001]))
        self.assertIsNone(self._order([]))


if __name__ == '__main__':
    unittest.main()
