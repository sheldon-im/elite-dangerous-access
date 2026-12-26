"""The pilot often switches to another window. What cannot be read meanwhile must not sound like a change in the game."""
from __future__ import annotations

import unittest

from elite_access.combat_tactical_monitor import CombatTacticalMonitor
from elite_access.i18n import use_language


class TargetTests(unittest.TestCase):
    def said(self, monitor, now, locked):
        with use_language('en'):
            return [text for text, *_ in monitor.update(now=now, combat_active=False, target_locked=locked, target_name='Eagle').alerts]

    def locked(self):
        monitor = CombatTacticalMonitor()
        for i in range(30):
            self.said(monitor, 10.0 + i / 10, True)
        self.assertEqual(self.said(monitor, 13.0, False), [])  # the reading of the target ends first
        return monitor

    def test_a_target_is_not_called_cleared_on_coming_back(self):
        monitor = self.locked()
        monitor.no_reading()
        self.assertNotIn('Target cleared', self.said(monitor, 60.0, False))
        self.assertNotIn('Target cleared', self.said(monitor, 60.1, True))

    def test_a_target_that_is_really_gone_is_still_said(self):
        monitor = self.locked()
        monitor.no_reading()
        spoken = [text for i in range(50) for text in self.said(monitor, 60.0 + i / 10, False)]
        self.assertEqual(spoken.count('Target cleared'), 1)


if __name__ == '__main__':
    unittest.main()
