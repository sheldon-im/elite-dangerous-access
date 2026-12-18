"""The first spoken line after start must be player language with the help key."""
from pathlib import Path
import sys
from contextlib import ExitStack
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'tests'), str(ROOT)]

import test_product_runtime as fixtures
from elite_access.i18n import use_language
from elite_access.product_provider import UnavailableMenuProvider

MENU_STATUS_TEXT = 'Unified Scaleform UI handler announces menus and cockpit panels.'
EXPECTED = {
    'en': 'Elite Dangerous Access is on. Press Control Alt F9 for help.',
    'ko': 'Elite Dangerous Access가 켜졌습니다. 도움말은 컨트롤 알트 F9를 누르세요.',
}


class ScaleformStatusProvider(UnavailableMenuProvider):
    """Menu provider whose status text is the old developer wording."""

    def status(self) -> dict:
        return {**super().status(), 'text': MENU_STATUS_TEXT}


class StartupNoticeTests(unittest.TestCase):
    def test_start_cycle_speaks_plain_ready_line_and_keeps_menu_status_in_trace(self):
        for lang, expected in EXPECTED.items():
            # Each language gets its own fixture, cleaned up before the next one starts.
            with self.subTest(lang=lang), ExitStack() as cleanup:
                case = fixtures.ProductWorkerTests(methodName='runTest')
                case.setUp()
                cleanup.callback(case.doCleanups)
                # The shared fixture pins Korean; switch after it is built.
                cleanup.enter_context(use_language(lang))
                worker = case.worker
                worker.provider_factory = ScaleformStatusProvider
                notices = []
                with patch.object(worker, 'notice', side_effect=lambda text, **_kw: notices.append(text)):
                    self.assertTrue(worker.start_cycle())
                cleanup.callback(worker.pause)
                self.assertEqual(notices, [expected])
                started = next(row for row in case.records if row['kind'] == 'product_cycle_started')
                self.assertEqual(started['payload']['menus']['text'], MENU_STATUS_TEXT)


if __name__ == '__main__':
    unittest.main(verbosity=2)
