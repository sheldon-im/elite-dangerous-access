"""Moving down a list never speaks the previous row's name with the new number."""
from __future__ import annotations

from pathlib import Path
import threading
import time
import unittest

from elite_access.i18n import use_language
from elite_access.menu_acquisition import HostContextProof
from elite_access.ui import UIProvider
from native.scaleform.models import UIFocusSnapshot
from test_ui_provider import CLOSED, CONTEXT


def _row(index, *texts, section='locationPanel'):
    return UIFocusSnapshot(
        screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp', screen_label='External Panel',
        section_name=section, section_label='Navigation', popup_label=None, control_name=None,
        control_class='LocationRow', texts=texts, focused_index=index)


class ListRowSettleTests(unittest.TestCase):
    def setUp(self):
        lang = use_language('en')
        lang.__enter__()
        self.addCleanup(lang.__exit__, None, None, None)
        self.rows = [_row(1, 'Dromi 1', '634Ls')]
        test = self

        class Reader:
            def read_focus(self, _context, *, gui_focus=None, should_abort=None):
                row = test.rows.pop(0) if len(test.rows) > 1 else test.rows[0]
                return (row() if callable(row) else row), time.monotonic_ns()

            def close(self):
                return CLOSED

        self.provider = provider = UIProvider(
            Path('C:/synthetic'), host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _project: Reader())
        provider.IDLE_POLL_SECONDS = 0.02
        provider.SETTLE_POLL_SECONDS = 0.005
        provider.SUBMENU_TRANSITION_POLL_SECONDS = 0.01
        provider.set_gui_focus(2)
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=object(), stop=stop)
        self.addCleanup(provider.stop)
        self.assertIn('Dromi 1', self.spoken())

    def spoken(self, *, started=True, wait=1.5):
        self.assertTrue(self.provider.publication_ready.wait(wait))
        self.provider.publication_ready.clear()
        message, = self.provider.poll_messages(verified_only=True)
        if started:
            self.provider.message_started(message)
            self.provider.message_finished(message, {'outcome': 'completed', 'status_code': 0}, True)
        return message.text

    def test_the_old_name_with_the_new_number_is_not_spoken(self):
        self.rows = [_row(2, 'Dromi 1', '633Ls'), _row(2, 'Mawson Dock', '634Ls')]
        self.assertEqual(self.spoken(), 'Mawson Dock, 634Ls, item 3')

    def test_the_old_name_is_known_even_when_that_row_was_never_spoken(self):
        self.rows = [_row(2, 'Mawson Dock', '634Ls')]
        self.assertIn('Mawson Dock', self.spoken(started=False))
        self.rows = [_row(3, 'Mawson Dock', '634Ls'), _row(3, "Pilots' Memorial", '634Ls')]
        self.assertEqual(self.spoken(), "Pilots' Memorial, 634Ls, item 4")

    def test_two_rows_with_the_same_name_are_both_spoken_while_the_distance_ticks(self):
        ticks = iter(range(1, 10_000))
        start = time.monotonic()
        self.rows = [lambda: _row(2, 'Dromi 1', f'{next(ticks)}Ls')]
        text = self.spoken()
        self.assertGreaterEqual(time.monotonic() - start, self.provider.LIST_ROW_CONFIRM_S - 0.02)
        self.assertRegex(text, r'^Dromi 1, \d+Ls, item 3$')

    def test_only_a_moved_number_in_the_same_list_asks_for_another_look(self):
        needs = UIProvider._needs_list_row_settle
        old = _row(1, 'Dromi 1', '634Ls')
        self.assertTrue(needs(old, _row(2, 'Dromi 1', '12.4Mm')))
        self.assertFalse(needs(old, _row(2, 'Dromi 2', '634Ls')))
        self.assertFalse(needs(old, _row(1, 'Dromi 1', '633Ls')))
        self.assertFalse(needs(old, _row(2, 'Dromi 1', '634Ls', section='other')))
        self.assertFalse(needs(old, _row(None, 'Dromi 1', '634Ls')))
        self.assertFalse(needs(None, old))


if __name__ == '__main__':
    unittest.main()
