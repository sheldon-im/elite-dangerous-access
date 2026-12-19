"""New Commander wizard (NewCommanderScreen2App): step position, package cards, starting
locations, and step summaries (package details, licence card), in Korean and English.

Synthetic trees mirror the live AS3 layout captured on build b1e9c86c (Odyssey 4.5.0.2):
card and location texts sit on the item renderer's skin, deeper than the generic 48-node
text walk reaches, and the stats / licence texts sit 15+ display levels below their panel.
"""
from __future__ import annotations

import itertools
import unittest

from elite_access.i18n import use_language
from native.scaleform.focus_format import format_ui_focus
from native.scaleform.focus_walk import _walk_focus_tree
from native.scaleform.models import UIFocusSnapshot

_ROOT = 'NewCommanderScreen2App'
_LABEL = 'core.components::Label'
_BUTTON = 'core.components::Button'


class _Tree:
    """Tiny display-tree builder plus the fake DiscoveryPacket surface the focus walker uses."""

    def __init__(self):
        self._addr = itertools.count(0x100, 0x10)
        self.nodes: dict[int, dict] = {}
        self.kids: dict[int, list[int]] = {}
        self.texts: dict[int, str] = {}
        self.objs: dict[int, dict] = {}
        self.menu = self

    # -- builder -----------------------------------------------------------------
    def add(self, parent, name=None, cls=None, *, text=None, values=None, refs=(), visible=True):
        addr = next(self._addr)
        kind = 'text' if text is not None else 'container'
        self.nodes[addr] = {'address': addr, 'owner_slot': addr, 'name': name, 'kind': kind, 'own_visible': visible}
        if text is not None:
            self.texts[addr] = text
        if parent is not None:
            self.kids.setdefault(parent, []).append(addr)
        if cls is not None:
            self.objs[addr] = {
                'as3': addr + 0x100000, 'traits': addr, 'owner_slot': addr, 'display': addr,
                'class': cls, 'own_visible': visible, 'values': dict(values or {}), 'refs': tuple(refs),
            }
        return addr

    def label(self, parent, name, text, *, depth=3):
        """A Label whose text sits `depth` levels below it (Label > instance > TextAreaSkin > text)."""
        lbl = self.add(parent, name, _LABEL)
        cur = lbl
        for _ in range(depth - 1):
            cur = self.add(cur)
        self.add(cur, text=text)
        return lbl

    def wrap(self, parent, levels, cls='core.components::VBox'):
        cur = parent
        for _ in range(levels):
            cur = self.add(cur, None, cls)
        return cur

    def padding(self, parent, count):
        """Non-text layout nodes (spacers, images) that the generic walk would spend its budget on."""
        for _ in range(count):
            self.add(parent, None, 'core.components::Spacer')

    # -- fake graph / menu -------------------------------------------------------
    def children(self, node):
        return [self.nodes[a] for a in self.kids.get(node['address'], ())]

    def text(self, node):
        return self.texts[node['address']]

    def from_display(self, addr, slot):
        if addr not in self.objs:
            raise ValueError('no_as3')
        return self.objs[addr]

    def class_name(self, obj):
        return obj['class']

    def value(self, obj, name, kind):
        if name not in obj['values']:
            raise ValueError('missing')
        return obj['values'][name]

    def reference(self, obj, name, *, text=False):
        if name not in obj['refs']:
            raise ValueError('missing_ref')
        queue = list(self.kids.get(obj['display'], ()))
        while queue:
            a = queue.pop(0)
            if name == '_skin':
                if self.objs.get(a, {}).get('class', '').endswith('Skin'):
                    return self.objs[a]
            elif self.nodes[a]['name'] == name:
                if a in self.objs:
                    return self.objs[a]
                return {'as3': a + 0x100000, 'owner_slot': a, 'display': a, 'own_visible': self.nodes[a]['own_visible']}
            queue.extend(self.kids.get(a, ()))
        raise ValueError('ref_not_found')


def _wizard(step: int, *, stepper_visible: bool = True):
    """Root > Content > canvas holding the stepper; returns (tree, content addr, canvas addr)."""
    t = _Tree()
    root = t.add(None, 'root1', _ROOT, values={'isOpen': True, 'isClosing': False}, refs=('content',))
    content = t.add(root, None, 'components::Content', values={'_isChildFocused': True}, refs=('stepper',))
    canvas = t.add(t.add(content), None, 'core.components::Canvas', values={'_isChildFocused': True})
    stepper = t.add(
        canvas, 'stepper', 'components::Stepper',
        values={'_isChildFocused': False, '_isFocused': False}, refs=('numberLabel', 'dots'), visible=stepper_visible,
    )
    hbox = t.add(stepper, None, 'core.components::HBox', values={'_isChildFocused': False, '_isFocused': False})
    t.label(hbox, None, 'Step')
    t.label(hbox, 'numberLabel', str(step))
    dots = t.add(stepper, 'dots', 'core.components::Canvas', values={'_isChildFocused': False, '_isFocused': False})
    t.add(t.add(dots, 'instance40'), None)  # skin holder
    holder = t.add(dots)
    for _ in range(5):
        t.add(holder)
    return t, content, canvas


def _screen(t, canvas, name, cls, refs=()):
    return t.add(canvas, name, cls, values={'_isChildFocused': True, '_isFocused': False}, refs=refs)


def _button(t, parent, name, text, *, focused):
    btn = t.add(parent, name, _BUTTON, values={'_isFocused': focused, '_enabled': True})
    t.add(t.add(btn, 'labelFieldContainer'), 'labelField', text=text)
    return btn


def _hit(t, content):
    return _walk_focus_tree(t, t.nodes[content], root_class=_ROOT)


def _obs(hit, lang):
    return UIFocusSnapshot(
        screen_kind='commander_creation', root_class=_ROOT,
        screen_label='신규 사령관 생성' if lang == 'ko' else 'New Commander',
        section_name=hit['section_name'], section_label=hit['section_label'], popup_label=hit['popup_label'],
        control_name=hit['control_name'], control_class=hit['control_class'],
        texts=hit['texts'], description=hit['description'], focused_index=hit['focused_index'],
        enabled=hit['enabled'], toggled=hit['toggled'], expanded=hit['expanded'],
    )


def _package_step(focused_index: int):
    t, content, canvas = _wizard(1)
    screen = _screen(t, canvas, 'selectPackageScreen', 'screens::SelectPackageScreen', refs=('packageSelector', 'backButton'))
    selector = t.add(
        screen, 'packageSelector', 'components.selectPackage::PackageSelector',
        values={'_isChildFocused': True, '_isFocused': False, '_focusedIndex': focused_index},
    )
    holder = t.add(selector)
    cards = (
        ('Horizons Sidewinder', 'Asellus Primus', 'Planetary OPS'),
        ('New Commander', 'Matet or LHS 3447', 'All Rounder'),
    )
    for idx, (title, location, loadout) in enumerate(cards):
        item = t.add(
            holder, None, 'components.selectPackage.itemRenderers::PackageItem',
            values={'_isFocused': idx == focused_index, '_enabled': True}, refs=('_skin',),
        )
        skin = t.add(
            t.add(item, f'instance{391 + idx}'), None, 'skins.selectPackage.itemRenderers::PackageItemSkin',
            refs=('packageType', 'packageTitle', 'shipModel', 'items', 'loadOutLabel', 'loadOutField'),
        )
        body = t.wrap(t.add(skin, 'container', 'core.components::Canvas'), 3)
        # 60 layout nodes before the first text: past the generic 48-node walk (live: text at node 63).
        t.padding(body, 60)
        t.label(body, 'packageType', '\r')
        t.label(body, 'packageTitle', f'{title}\r')
        t.label(body, 'shipModel', 'Sidewinder\r')
        items = t.add(t.wrap(body, 2), 'items', 'core.components::VDataPane')
        rows = t.add(t.add(items), None, 'core.components::Box')
        for lbl, val in (('Location', location), ('Balance', '1,000 Cr')):
            row = t.add(rows, None, 'components.selectPackage.itemRenderers::InfoItem')
            t.add(row, None, 'core.components::Spacer')
            t.label(row, 'label', f'{lbl}\r')
            t.label(row, 'contents', f'{val}\r')
        t.label(body, 'loadOutLabel', 'Loadout')
        t.label(body, 'loadOutField', loadout)
    _button(t, screen, 'backButton', 'Back', focused=False)
    return t, content


def _location_step(focused: str):
    t, content, canvas = _wizard(4)
    screen = _screen(t, canvas, 'selectLocationScreen', 'screens::SelectLocationScreen')
    t.label(screen, None, 'Starting Location')
    box = t.wrap(screen, 3)
    for name, title, desc in (
        ('trainingZoneButton', 'Matet', 'A permit-controlled area. This option is recommended for new Commanders.'),
        ('packageLocationButton', 'LHS 3447', 'Recommended as a starting location for seasoned Commanders.'),
    ):
        btn = t.add(box, name, _BUTTON, values={'_isFocused': name == focused, '_enabled': True}, refs=('_skin',))
        skin = t.add(
            t.add(btn, 'instance244'), None, 'skins.selectLocation::LocationItemSkin',
            refs=('title', 'systemDescription', 'warningField'),
        )
        body = t.wrap(t.add(skin, 'container', 'core.components::Canvas'), 4)
        t.padding(body, 45)  # live: first text at node 49 of 52
        t.label(body, 'title', f'{title}\r')
        t.label(body, 'systemDescription', f'{desc}\r')
    _button(t, screen, 'backButton', 'Back', focused=focused == 'backButton')
    return t, content


def _details_step(focused: str):
    t, content, canvas = _wizard(2)
    screen = _screen(
        t, canvas, 'packageDetailsScreen', 'screens::PackageDetailsScreen',
        refs=('panel', 'loadoutSticker', 'locationSticker', 'balanceSticker', 'backButton', 'confirmButton'),
    )
    panel = t.add(
        t.wrap(screen, 2), 'panel', 'components.packageDetails::PackageDetailsPanel',
        refs=('packageTitle', 'shipModel', 'sections', 'descriptionField'),
    )
    t.label(panel, 'packageTitle', 'New Commander\r')
    t.label(panel, 'shipModel', 'Sidewinder')
    sections = t.add(panel, 'sections', 'core.components::VDataPane')
    for heading, lines in (
        ('Movement', (('Top Speed', '221m/s'), ('Boost Speed', '322m/s'))),
        ('Core', (('Shields', '72'), ('Hull Mass', '25.0 t'))),
    ):
        sec = t.add(t.wrap(sections, 2), None, 'components.packageDetails.itemRenderers::Section')
        t.label(sec, 'heading', heading)
        # Rows sit 15+ levels below `sections`, past the 14-level table walker.
        deep = t.wrap(t.add(sec, 'lines', 'core.components::VDataPane'), 8)
        for lbl, val in lines:
            row = t.add(deep, None, 'components.packageDetails.itemRenderers::StatLine')
            t.label(row, 'label', f'{lbl}\r')
            t.label(row, 'valueLabel', f'{val}\r')
    t.label(t.wrap(panel, 2), 'descriptionField', 'Stock Sidewinder.\r')
    stickers = t.wrap(screen, 4)
    for name, lbl, val in (('loadoutSticker', 'Loadout', 'All Rounder'), ('balanceSticker', 'Balance', '1,000 Cr')):
        st = t.add(stickers, name, 'components.packageDetails::DetailSticker', refs=('label', 'detailField'))
        t.label(t.add(st, 'detailIcon'), 'label', lbl)
        t.label(st, 'detailField', val)
    buttons = t.add(screen, None, 'core.components::HBox', values={'_isChildFocused': True})
    _button(t, buttons, 'backButton', 'Back', focused=focused == 'backButton')
    _button(t, buttons, 'confirmButton', 'Continue', focused=focused == 'confirmButton')
    return t, content


def _summary_step(focused: str):
    t, content, canvas = _wizard(5)
    screen = _screen(t, canvas, 'summaryScreen', 'screens::SummaryScreen', refs=('license', 'summaryConfirmation', 'backButton'))
    body = t.wrap(screen, 3)
    lic = t.add(body, 'license', 'components.summary::SummaryLicense')
    deep = t.wrap(lic, 9)
    t.label(deep, None, "Pilot's Licence")
    t.label(deep, None, 'CMDR')
    t.label(deep, 'commanderName', 'Tester')
    ship = t.add(t.wrap(deep, 3), 'shipModelSection', 'core.components::VBox')
    t.label(ship, None, 'Current Ship')
    t.label(ship, 'shipModelField', 'Sidewinder')
    conf = t.add(t.wrap(body, 2), 'summaryConfirmation', 'components.summary::SummaryConfirmation', values={'_isChildFocused': True})
    t.label(conf, None, 'You are ready\r')
    t.label(conf, None, 'Your licence is ready for registration.\rGood luck, Commander.\r')
    _button(t, conf, 'confirmButton', 'Confirm', focused=focused == 'confirmButton')
    _button(t, screen, 'backButton', 'Back', focused=focused == 'backButton')
    return t, content


class NewCommanderWizardTests(unittest.TestCase):
    def test_package_cards_read_title_ship_rows_loadout_and_position(self):
        t0, c0 = _package_step(0)
        t1, c1 = _package_step(1)
        with use_language('en'):
            hit0 = _hit(t0, c0)
            self.assertEqual(hit0['section_label'], 'Step 1 of 5')
            self.assertEqual(
                hit0['texts'],
                ('Horizons Sidewinder', 'Sidewinder', 'Location: Asellus Primus', 'Balance: 1,000 Cr',
                 'Loadout: Planetary OPS', '1 of 2'),
            )
            self.assertIsNone(hit0['focused_index'])
            self.assertEqual(
                format_ui_focus(_obs(hit0, 'en')),
                'New Commander, Step 1 of 5, Horizons Sidewinder, Sidewinder, Location: Asellus Primus, '
                'Balance: 1,000 Cr, Loadout: Planetary OPS, 1 of 2',
            )
            hit1 = _hit(t1, c1)
            # Moving Right within the same step reads only the new card, not the step again.
            self.assertEqual(
                format_ui_focus(_obs(hit1, 'en'), prev_obs=_obs(hit0, 'en')),
                'New Commander, Sidewinder, Location: Matet or LHS 3447, Balance: 1,000 Cr, '
                'Loadout: All Rounder, 2 of 2',
            )
        with use_language('ko'):
            hit0 = _hit(t0, c0)
            self.assertEqual(
                format_ui_focus(_obs(hit0, 'ko')),
                '신규 사령관 생성, 5단계 중 1단계, Horizons Sidewinder, Sidewinder, Location: Asellus Primus, '
                'Balance: 1,000 Cr, Loadout: Planetary OPS, 2개 중 1',
            )

    def test_location_buttons_read_system_and_description(self):
        for lang, step, desc_tok in (('en', 'Step 4 of 5', 'Description'), ('ko', '5단계 중 4단계', '설명')):
            with use_language(lang):
                t, c = _location_step('trainingZoneButton')
                hit = _hit(t, c)
                self.assertEqual(hit['texts'], ('Matet',))
                self.assertEqual(
                    format_ui_focus(_obs(hit, lang)).split(', ', 1)[1],
                    f'{step}, Matet, {desc_tok}: A permit-controlled area. This option is recommended for new Commanders.',
                )
                t, c = _location_step('packageLocationButton')
                hit = _hit(t, c)
                self.assertEqual(hit['texts'], ('LHS 3447',))
                self.assertEqual(hit['description'], 'Recommended as a starting location for seasoned Commanders.')

    def test_package_details_summary_spoken_once_per_step(self):
        expected = (
            'New Commander, Sidewinder, Movement, Top Speed: 221m/s, Boost Speed: 322m/s, Core, '
            'Shields: 72, Hull Mass: 25.0 t, Loadout: All Rounder, Balance: 1,000 Cr, Stock Sidewinder.'
        )
        for lang, step, desc_tok in (('en', 'Step 2 of 5', 'Description'), ('ko', '5단계 중 2단계', '설명')):
            with use_language(lang):
                tb, cb = _details_step('backButton')
                tc, cc = _details_step('confirmButton')
                back = _obs(_hit(tb, cb), lang)
                cont = _obs(_hit(tc, cc), lang)
                self.assertEqual(back.texts, ('Back',))
                self.assertEqual(back.description, expected)
                self.assertTrue(format_ui_focus(back).endswith(f'{step}, Back, {desc_tok}: {expected}'))
                # Arrowing to Continue on the same step reads just the button.
                self.assertEqual(format_ui_focus(cont, prev_obs=back), 'Continue')
                # Repeat (full) re-reads the whole step.
                self.assertIn(expected, format_ui_focus(cont, prev_obs=back, full=True))

    def test_summary_reads_licence_and_confirmation_before_confirm(self):
        expected = (
            "Pilot's Licence, CMDR, Tester, Current Ship, Sidewinder, You are ready, "
            'Your licence is ready for registration. Good luck, Commander.'
        )
        for lang, step in (('en', 'Step 5 of 5'), ('ko', '5단계 중 5단계')):
            with use_language(lang):
                t, c = _summary_step('confirmButton')
                hit = _hit(t, c)
                self.assertEqual(hit['texts'], ('Confirm',))
                self.assertEqual(hit['section_label'], step)
                self.assertEqual(hit['description'], expected)
                self.assertNotIn('Confirm', hit['description'].split(', '))

    def test_no_step_label_when_stepper_hidden(self):
        t, content, canvas = _wizard(1, stepper_visible=False)
        screen = _screen(t, canvas, 'enterNameScreen', 'screens::EnterNameScreen')
        _button(t, screen, 'confirmButton', 'Continue', focused=True)
        for lang in ('en', 'ko'):
            with use_language(lang):
                hit = _hit(t, content)
                self.assertEqual(hit['texts'], ('Continue',))
                self.assertIsNone(hit['section_label'])


if __name__ == '__main__':
    unittest.main()
