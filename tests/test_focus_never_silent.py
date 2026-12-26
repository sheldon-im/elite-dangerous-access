"""Never-silent focus fallback (Refs #13 step 1).

A focused control with no readable text and no fallback label is spoken by its role
('Button', 'List item', ...) instead of being dropped, and the provider logs a
ui_focus_unlabelled event with the control's class path.
"""
from __future__ import annotations

from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch

from elite_access.i18n import use_language
from elite_access.menu_acquisition import HostContextProof
from elite_access.product_provider import ProductContext, ProviderStopProof
from elite_access.ui import UIProvider
from native.current_menu_probe import BUILD_ID
from native.scaleform.focus import read_active_ui_focus
from native.scaleform.focus_format import format_ui_focus
from native.scaleform.labels import CONTROL_FALLBACK_LABELS, _control_role_label
from native.scaleform.models import UIFocusSnapshot

_CONTEXT = ProductContext('a' * 64, 'never-silent-test', 1, 11, 123456, 'C:/synthetic/Game.exe')
_CLOSED = ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')
_GAME = {'pid': 10, 'creation': 1, 'path': 'C:/synthetic/Game.exe'}
_ROOT = 'NewCommanderScreen2App'


class _Tree:
    """Minimal display tree + fake DiscoveryPacket / MenuPacket surface."""

    def __init__(self):
        self._next = 0x100
        self.nodes: dict[int, dict] = {}
        self.kids: dict[int, list[int]] = {}
        self.texts: dict[int, str] = {}
        self.objs: dict[int, dict] = {}
        self.refs: dict[tuple[int, str], dict] = {}
        self.menu = self

    def add(self, parent, name=None, cls=None, *, text=None, values=None, visible=True):
        addr = self._next
        self._next += 0x10
        self.nodes[addr] = {
            'address': addr, 'owner_slot': addr, 'name': name,
            'kind': 'text' if text is not None else 'container', 'own_visible': visible,
        }
        if text is not None:
            self.texts[addr] = text
        if parent is not None:
            self.kids.setdefault(parent, []).append(addr)
        if cls is not None:
            self.objs[addr] = {
                'as3': addr + 0x100000, 'traits': addr, 'owner_slot': addr, 'display': addr,
                'class': cls, 'own_visible': visible, 'values': dict(values or {}),
            }
        return addr

    def label(self, parent, text, cls='core.components::Label'):
        lbl = self.add(parent, None, cls, values={'_editable': False})
        self.add(self.add(self.add(lbl, 'instance1'), None), text=text)
        return lbl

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
        ref = self.refs.get((obj['display'], name))
        if ref is None:
            raise ValueError('missing_ref')
        return ref


class _StubSession:
    def __init__(self):
        self.game = _GAME
        self.build_id = BUILD_ID
        self.module_base = 0x140000000
        self.supports_fast_packet = False
        self.supports_read_batch = False
        self.packet_id = None
        self.connection_failed = False
        self.closed = False

    def begin(self, max_requests, max_ms, fast=False):
        self.packet_id = 1

    def end_retry(self):
        self.packet_id = None
        return {'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 4}

    def discard(self):
        self.packet_id = None


def _read_with_focused(control_cls: str, control_name: str | None, lang: str) -> UIFocusSnapshot | None:
    """Root > screen > one focused control with no text anywhere under it."""
    t = _Tree()
    root = t.add(None, 'root', _ROOT, values={'isOpen': True, 'isClosing': False, '_isChildFocused': True})
    screen = t.add(root, 'someScreen', 'screens::SomeScreen', values={'_isChildFocused': True})
    ctrl = t.add(screen, control_name, control_cls, values={'_isFocused': True, '_enabled': True})
    t.add(t.add(ctrl, 'background'), None)  # artwork only, no text
    chosen = (2, _ROOT, 'commander_creation', 'New Commander', t, {'root': hex(root)}, t.objs[root])
    with use_language(lang), patch('native.scaleform.focus._select_active_root', return_value=chosen):
        return read_active_ui_focus(_StubSession(), game=_GAME, gui_focus=None)


class ControlRoleLabelTests(unittest.TestCase):
    def test_role_words_ko_and_en(self):
        cases = (
            ('core.components::Button', '버튼', 'Button'),
            ('components.selectPackage.itemRenderers::PackageItem', '목록 항목', 'List item'),
            ('core.components::HSlider', '슬라이더', 'Slider'),
            ('core.components::ComboBox', '콤보상자', 'Combo box'),
            ('core.components::CheckBox', '체크박스', 'Checkbox'),
            ('components::VerticalTab', '탭', 'Tab'),
            ('components.status::TableRow', '목록 항목', 'List item'),
            ('core.components::NumericStepper', '값 조절기', 'Stepper'),
            ('components::Mystery', '이름 없는 항목', 'Unlabelled control'),
            (None, '이름 없는 항목', 'Unlabelled control'),
        )
        for cls, ko, en in cases:
            with self.subTest(cls=cls):
                with use_language('ko'):
                    self.assertEqual(_control_role_label(cls), ko)
                with use_language('en'):
                    self.assertEqual(_control_role_label(cls), en)


class NeverSilentFocusTests(unittest.TestCase):
    def test_textless_button_is_spoken_by_role_and_marked_unlabelled(self):
        for lang, role, spoken in (
            ('en', 'Button', 'New Commander, Button'),
            ('ko', '버튼', 'New Commander, 버튼'),
        ):
            with self.subTest(lang=lang):
                snap = _read_with_focused('core.components::Button', 'mysteryButton', lang)
                self.assertIsNotNone(snap)  # previously dropped: no speech, no log event
                self.assertEqual(snap.texts, (role,))
                self.assertTrue(snap.unlabelled)
                self.assertEqual(snap.class_path, (_ROOT, 'SomeScreen', 'Button'))
                rec = snap.to_record()
                self.assertTrue(rec['unlabelled'])
                self.assertEqual(rec['class_path'], [_ROOT, 'SomeScreen', 'Button'])
                with use_language(lang):
                    self.assertEqual(format_ui_focus(snap), spoken)

    def test_control_with_fallback_label_is_not_marked_unlabelled(self):
        name = next(iter(CONTROL_FALLBACK_LABELS))
        for lang in ('en', 'ko'):
            with self.subTest(lang=lang):
                snap = _read_with_focused('core.components::Button', name, lang)
                self.assertIsNotNone(snap)
                self.assertEqual(snap.texts, ())
                self.assertFalse(snap.unlabelled)
                self.assertEqual(snap.class_path, ())
                with use_language(lang):
                    self.assertTrue(format_ui_focus(snap).endswith(CONTROL_FALLBACK_LABELS[name]))

    def test_provider_logs_ui_focus_unlabelled(self):
        snap = _read_with_focused('core.components::Button', 'mysteryButton', 'en')

        class _Reader:
            def read_focus(self, context, *, gui_focus, should_abort=None):
                return snap, time.monotonic_ns()

            def close(self):
                return _CLOSED

        with use_language('en'):
            provider = UIProvider(
                Path('C:/synthetic'),
                host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                _reader_factory=lambda _p: _Reader(),
            )
            stop = threading.Event()
            provider.start(_CONTEXT, owned_handle=object(), stop=stop)
            try:
                self.assertTrue(provider.publication_ready.wait(2.0))
                msgs = provider.poll_messages(verified_only=True)
                self.assertEqual([m.text for m in msgs], ['New Commander, Button'])
                recs = provider.drain_records()
                unl = [r for r in recs if r.get('kind') == 'ui_focus_unlabelled']
                self.assertEqual(len(unl), 1)
                self.assertEqual(unl[0]['root_class'], _ROOT)
                self.assertEqual(unl[0]['control_name'], 'mysteryButton')
                self.assertEqual(unl[0]['class_path'], [_ROOT, 'SomeScreen', 'Button'])
                self.assertEqual(len([r for r in recs if r.get('kind') == 'ui_focus_verified']), 1)
            finally:
                stop.set()
                self.assertTrue(provider.stop().complete)


if __name__ == '__main__':
    unittest.main()
