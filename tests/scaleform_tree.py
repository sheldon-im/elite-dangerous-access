"""A small stand-in for the game's drawn parts, for readers that go by class, field and visibility."""
from __future__ import annotations

from types import SimpleNamespace


class Tree:
    """Build parts with ``part`` and ``text``. Parts have no name unless given one, as in most of the game."""

    def __init__(self):
        self.objects, self.kids, self.texts, self.nodes, self.count = {}, {}, {}, {}, 0
        self.menu = SimpleNamespace(children=lambda n: self.kids.get(n['address'], []),
                                    text=lambda n: self.texts[n['address']])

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
                'as3': node['address'] + 0x100000, 'traits': hash(cls), 'owner_slot': node['owner_slot'],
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

    def reference(self, obj, name, **_kwargs):
        node = obj['values'].get(name)
        if not isinstance(node, dict):
            raise ValueError('missing_ref')
        return {'as3': node['address'] + 0x100000, 'display': node['address'], 'traits': 0,
                'owner_slot': node['owner_slot'], 'own_visible': node['own_visible'], 'values': {}}
