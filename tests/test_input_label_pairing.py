"""Unnamed-label pairing for text inputs (Refs #13 step 2).

An unnamed text input takes the nearest static text (Label / TextArea) before it in the
same container, skipping spacers and stopping at any other control. Layout mirrors the
live New Commander 'Name your ship' step (build b1e9c86c).
"""
from __future__ import annotations

import unittest

from elite_access.i18n import use_language
from native.scaleform.focus_walk import _walk_focus_tree
from test_focus_never_silent import _ROOT, _Tree


def _ship_name_step(*, extra_before_id_plate=None, jump_past_holder=False):
    """nameEntry > holder > [heading TextArea, Spacer, Label, nameInput, Spacer, Label, idPlateInput]."""
    t = _Tree()
    entry = t.add(None, 'nameEntry', 'components::ShipNameEntry', values={'_isChildFocused': True})
    holder = t.add(entry)  # unnamed display holder, no AS3 component (live: '1:')
    t.label(holder, 'Choose a name for your ship\r', cls='core.components::TextArea')
    t.add(holder, None, 'core.components::Spacer')
    t.label(holder, 'Ship Name')
    name_in = t.add(holder, 'nameInputField', 'components::PixelLimitInputField', values={'_isFocused': False})
    t.add(t.add(name_in, 'textField'), None)
    t.add(holder, None, 'core.components::Spacer')
    if extra_before_id_plate is not None:
        extra_before_id_plate(t, holder)
    t.label(holder, 'Ship ID-Plate')
    id_in = t.add(holder, 'idPlateInputField', 'core.components::InputField', values={'_isFocused': False})
    t.add(t.add(id_in, 'textField'), None)
    return t, entry, holder, name_in, id_in


def _focus(t, entry, holder, target, *, jump_past_holder):
    t.objs[target]['values']['_isFocused'] = True
    if jump_past_holder:
        # The walk follows nameEntry._mostRecentlyFocusedChild straight to the field,
        # so the unnamed holder never appears among the field's ancestors.
        t.refs[(entry, '_mostRecentlyFocusedChild')] = t.objs[target]
    return _walk_focus_tree(t, t.nodes[entry], root_class=_ROOT)



class PrecedingLabelPairingTests(unittest.TestCase):
    def test_ship_name_fields_take_the_label_before_them(self):
        for jump in (False, True):
            for lang, empty in (('en', 'Empty'), ('ko', '비어 있음')):
                with self.subTest(jump_past_holder=jump, lang=lang), use_language(lang):
                    t, entry, holder, name_in, id_in = _ship_name_step()
                    hit = _focus(t, entry, holder, name_in, jump_past_holder=jump)
                    self.assertEqual(hit['texts'], ('Ship Name', empty))
                    t, entry, holder, name_in, id_in = _ship_name_step()
                    hit = _focus(t, entry, holder, id_in, jump_past_holder=jump)
                    # Skips the Spacer; never reaches 'Ship Name' or the heading.
                    self.assertEqual(hit['texts'], ('Ship ID-Plate', empty))

    def test_textarea_label_counts_and_heading_only_when_nothing_closer(self):
        with use_language('en'):
            t, entry, holder, name_in, _ = _ship_name_step()
            # Remove the 'Ship Name' Label: the TextArea heading is now the nearest text.
            kids = t.kids[holder]
            kids.remove(kids[2])
            hit = _focus(t, entry, holder, name_in, jump_past_holder=False)
            self.assertEqual(hit['texts'], ('Choose a name for your ship', 'Empty'))

    def test_search_stops_at_another_control(self):
        def _button_between(t, holder):
            btn = t.add(holder, 'randomButton', 'core.components::Button')
            t.label(btn, 'Random')

        with use_language('en'):
            t, entry, holder, name_in, id_in = _ship_name_step(extra_before_id_plate=_button_between)
            # Move the ID-plate label before the button so only the button sits between.
            kids = t.kids[holder]
            id_label = kids[-2]
            kids.remove(id_label)
            kids.insert(kids.index(t.nodes[name_in]['address']) + 1, id_label)
            hit = _focus(t, entry, holder, id_in, jump_past_holder=False)
            self.assertNotIn('Ship ID-Plate', hit['texts'])
            self.assertNotIn('Ship Name', hit['texts'])
            self.assertEqual(hit['texts'], ('Empty',))

    def test_editable_textarea_before_field_is_a_control(self):
        def _editable_area(t, holder):
            area = t.add(holder, None, 'core.components::TextArea', values={'_editable': True})
            t.add(t.add(area, 'instance9'), text='typed notes')

        with use_language('en'):
            t, entry, holder, name_in, id_in = _ship_name_step(extra_before_id_plate=_editable_area)
            kids = t.kids[holder]
            kids.remove(kids[-2])  # drop the 'Ship ID-Plate' Label
            hit = _focus(t, entry, holder, id_in, jump_past_holder=False)
            self.assertEqual(hit['texts'], ('Empty',))


if __name__ == '__main__':
    unittest.main()
